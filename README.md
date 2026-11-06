# FlowForge

FlowForge is a local tool for automating code modification workflows around existing Codex CLI sessions.

The first listener implementation passively records app-server protocol messages for an existing thread. The interface layer reads and filters those raw records for later scripts. The scripts layer exposes the existing prompt-delivery operation through the new package. See [listener usage](src/flowforge/listener/README.md), [interface usage](src/flowforge/interfaces/README.md), and [scripts usage](src/flowforge/scripts/README.md) for setup and command examples.

## Configuration

Install the Python dependency with `python3 -m pip install -r requirements.txt`, then copy `config.example.yaml` to the ignored, local `config.yaml` and edit it as needed. If `config.yaml` is absent, FlowForge uses built-in defaults.

Configuration contains the Codex executable, app-server socket, protocol-log directory, conversation-history directory, and timezone. Relative paths are resolved from the FlowForge repository root; `~` is expanded. Invalid YAML, unknown keys, and invalid values produce an error. Command-line options override YAML values, which override built-in defaults. Pass `--config /path/to/config.yaml` to select another file.
