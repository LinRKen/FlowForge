"""Lightweight, generic external plugin loader and turn lifecycle hooks for FlowForge-agy."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from flowforge.agy.runner import AgyTurnResult
from flowforge.config import FlowForgeConfig

_UNSET = object()
UNSET: Any = _UNSET


@dataclass(frozen=True)
class PluginManifest:
    """Metadata loaded from an external plugin's plugin.json."""

    id: str
    name: str
    version: str
    description: str
    entry: str
    ui_entry: str | None
    root_dir: Path
    enabled: bool = True

    def as_dict(self) -> dict[str, Any]:
        ui_url = f"/api/plugins/{self.id}/ui/{self.ui_entry}" if self.ui_entry else None
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "ui_url": ui_url,
            "api_base": f"/api/plugins/{self.id}",
            "enabled": self.enabled,
            "root_dir": str(self.root_dir),
        }


@dataclass
class TurnHookContext:
    """Context passed to plugin lifecycle hooks around a single harness turn."""

    scope: str
    harness: str
    driver: str
    conversation_id: str | None
    cwd: Path
    prompt: str
    effective_prompt: str
    model: str | None = None
    effort: str | None = None
    mode: str | None = None
    images: list[str] | None = None
    thread_entry: dict[str, Any] | None = None
    attempt: int = 1
    force_ledger_replay: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class BeforeTurnAction:
    """Optional directive returned by a plugin before running a turn."""

    allow: bool = True
    block_reason: str | None = None
    suspend_reason: str | None = None
    override_conversation_id: Any = UNSET
    override_prompt: str | None = None
    force_ledger_replay: bool = False
    note: str | None = None


@dataclass
class AfterTurnAction:
    """Optional directive returned by a plugin after a turn finishes."""

    retry: bool = False
    override_conversation_id: Any = UNSET
    override_prompt: str | None = None
    force_ledger_replay: bool = False
    suspend_reason: str | None = None
    note: str | None = None


class PluginHostAPI:
    """Controlled host capability facade injected into external plugins."""

    def __init__(
        self,
        config: FlowForgeConfig,
        *,
        list_active_turns_fn: Callable[[], list[dict[str, Any]]] | None = None,
        resume_turn_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        notify_room_event_fn: Callable[[str, str, str, str | None], Any] | None = None,
    ) -> None:
        self.config = config
        self._list_active_turns_fn = list_active_turns_fn
        self._resume_turn_fn = resume_turn_fn
        self._notify_room_event_fn = notify_room_event_fn

    def get_data_dir(self, plugin_id: str) -> Path:
        safe = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "_" for ch in str(plugin_id or "plugin"))
        base = self.config.runs_dir.parent / "plugins" / (safe or "plugin")
        base.mkdir(parents=True, exist_ok=True)
        return base

    def list_active_turns(self) -> list[dict[str, Any]]:
        if self._list_active_turns_fn is None:
            return []
        try:
            return list(self._list_active_turns_fn() or [])
        except Exception:
            return []

    def resume_turn(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._resume_turn_fn is None:
            raise RuntimeError("当前运行模式未挂载 Web 恢复回调，无法自动续跑挂起回合。")
        return self._resume_turn_fn(payload)

    def notify_room_event(
        self,
        room_id: str,
        *,
        kind: str,
        content: str,
        dedupe_key: str | None = None,
    ) -> Any:
        if self._notify_room_event_fn is None:
            return None
        try:
            return self._notify_room_event_fn(room_id, kind, content, dedupe_key)
        except Exception:
            return None


class FlowForgePlugin:
    """Base class for external FlowForge-agy plugins."""

    manifest: PluginManifest
    host: PluginHostAPI | None = None

    def setup(self, host: PluginHostAPI) -> None:
        self.host = host

    def before_turn(self, ctx: TurnHookContext) -> BeforeTurnAction | None:
        _ = ctx
        return None

    def on_turn_result(self, ctx: TurnHookContext, result: AgyTurnResult) -> AfterTurnAction | None:
        _ = (ctx, result)
        return None

    def register_routes(self, app: Any, prefix: str) -> None:
        _ = (app, prefix)

    def get_status(self) -> dict[str, Any]:
        return {"ok": True}


def _load_manifest(plugin_dir: Path) -> PluginManifest:
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"缺少插件清单：{manifest_path}")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"插件清单格式非法：{manifest_path}")
    pid = str(raw.get("id") or plugin_dir.name).strip()
    if not pid or any(ch in pid for ch in ("/", "\\", "..", " ")):
        raise ValueError(f"非法插件 ID：{pid!r}")
    entry = str(raw.get("entry") or "plugin.py").strip()
    ui_raw = raw.get("ui_entry")
    ui_entry = str(ui_raw).strip() if isinstance(ui_raw, str) and ui_raw.strip() else None
    return PluginManifest(
        id=pid,
        name=str(raw.get("name") or pid).strip(),
        version=str(raw.get("version") or "0.1.0").strip(),
        description=str(raw.get("description") or "").strip(),
        entry=entry,
        ui_entry=ui_entry,
        root_dir=plugin_dir.resolve(),
        enabled=bool(raw.get("enabled", True)),
    )


def _instantiate_plugin(manifest: PluginManifest) -> FlowForgePlugin:
    entry_path = (manifest.root_dir / manifest.entry).resolve()
    if manifest.root_dir not in entry_path.parents or not entry_path.is_file():
        raise FileNotFoundError(f"插件入口文件不存在或越界：{entry_path}")
    digest = hashlib.sha256(str(entry_path).encode("utf-8")).hexdigest()[:12]
    mod_name = f"flowforge_ext_plugin_{manifest.id.replace('-', '_')}_{digest}"
    spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载插件模块：{entry_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)

    factory = getattr(mod, "create_plugin", None)
    if callable(factory):
        inst = factory(manifest)
    else:
        plugin_cls = getattr(mod, "Plugin", None)
        if not isinstance(plugin_cls, type) or not issubclass(plugin_cls, FlowForgePlugin):
            raise TypeError(f"插件 {manifest.id} 必须导出 create_plugin(manifest) 或 FlowForgePlugin 子类 Plugin")
        inst = plugin_cls()
    if not isinstance(inst, FlowForgePlugin):
        raise TypeError(f"插件 {manifest.id} 实例必须继承 FlowForgePlugin")
    inst.manifest = manifest
    return inst


class PluginManager:
    """Loads configured external plugins and dispatches lifecycle hooks safely."""

    def __init__(self, config: FlowForgeConfig, host: PluginHostAPI | None = None) -> None:
        self.config = config
        self.host = host or PluginHostAPI(config)
        self._lock = threading.RLock()
        self._plugins: dict[str, FlowForgePlugin] = {}
        self._errors: list[dict[str, str]] = []
        self._load_all()

    def _load_all(self) -> None:
        for raw_dir in getattr(self.config, "plugins", ()) or ():
            pdir = Path(raw_dir).expanduser().resolve()
            try:
                manifest = _load_manifest(pdir)
                if not manifest.enabled:
                    continue
                plugin = _instantiate_plugin(manifest)
                plugin.setup(self.host)
                self._plugins[manifest.id] = plugin
            except Exception as exc:
                self._errors.append({"path": str(pdir), "error": str(exc)})

    @property
    def plugins(self) -> list[FlowForgePlugin]:
        with self._lock:
            return list(self._plugins.values())

    @property
    def load_errors(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._errors)

    def get(self, plugin_id: str) -> FlowForgePlugin | None:
        with self._lock:
            return self._plugins.get(plugin_id)

    def list_descriptors(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for plugin in self.plugins:
            entry = plugin.manifest.as_dict()
            try:
                entry["status"] = plugin.get_status()
            except Exception as exc:
                entry["status"] = {"ok": False, "error": str(exc)}
            items.append(entry)
        return items

    def register_web_routes(self, app: Any) -> None:
        for plugin in self.plugins:
            prefix = f"/api/plugins/{plugin.manifest.id}"
            try:
                plugin.register_routes(app, prefix)
            except Exception as exc:
                with self._lock:
                    self._errors.append({"path": str(plugin.manifest.root_dir), "error": f"register_routes: {exc}"})

    def run_before_turn(self, ctx: TurnHookContext) -> BeforeTurnAction | None:
        for plugin in self.plugins:
            try:
                action = plugin.before_turn(ctx)
            except Exception:
                continue
            if action is None:
                continue
            if not action.allow or action.suspend_reason or action.block_reason:
                return action
            if (
                action.override_conversation_id is not UNSET
                or action.override_prompt is not None
                or action.force_ledger_replay
            ):
                return action
        return None

    def run_on_turn_result(self, ctx: TurnHookContext, result: AgyTurnResult) -> AfterTurnAction | None:
        for plugin in self.plugins:
            try:
                action = plugin.on_turn_result(ctx, result)
            except Exception:
                continue
            if action is None:
                continue
            if action.retry or action.suspend_reason:
                return action
        return None


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_MANAGER: PluginManager | None = None
_ACTIVE_PATHS: tuple[Path, ...] = ()


def set_active_plugin_manager(manager: PluginManager | None) -> None:
    """Bind the live web PluginManager so runner hooks share the exact same instance."""
    global _ACTIVE_MANAGER, _ACTIVE_PATHS
    with _ACTIVE_LOCK:
        _ACTIVE_MANAGER = manager
        _ACTIVE_PATHS = tuple(manager.config.plugins) if manager is not None else ()


def get_active_plugin_manager(config: FlowForgeConfig) -> PluginManager | None:
    """Return the active PluginManager for config, lazily loading if plugins are configured."""
    plugin_paths = tuple(getattr(config, "plugins", ()) or ())
    if not plugin_paths:
        return None
    global _ACTIVE_MANAGER, _ACTIVE_PATHS
    with _ACTIVE_LOCK:
        if _ACTIVE_MANAGER is not None and _ACTIVE_PATHS == plugin_paths:
            return _ACTIVE_MANAGER
        mgr = PluginManager(config)
        _ACTIVE_MANAGER = mgr
        _ACTIVE_PATHS = plugin_paths
        return mgr
