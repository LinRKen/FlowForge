# FlowForge

FlowForge is a local tool for automating code modification workflows around existing Codex CLI sessions.

The first listener implementation passively records app-server protocol messages for an existing thread. The interface layer reads and filters those raw records for later scripts. See [listener usage](src/flowforge/listener/README.md) and [interface usage](src/flowforge/interfaces/README.md) for setup and command examples.
