# FlowForge

FlowForge is a local tool for automating code modification workflows around existing Codex CLI sessions.

The first listener implementation passively records app-server protocol messages for an existing thread. The interface layer reads and filters those raw records for later scripts. The scripts layer exposes the existing prompt-delivery operation through the new package. See [listener usage](src/flowforge/listener/README.md), [interface usage](src/flowforge/interfaces/README.md), and [scripts usage](src/flowforge/scripts/README.md) for setup and command examples.
