# Workspace registration sync

The server can register eligible workspaces through the configured catalog source. The registration service records the repository and its workspace identity.

In delegated mode, the configured content and Git backends must be able to reach the repository. Workspace registration preserves the existing rules for ownership, visibility and repository access.

See [Architecture seams](architecture/seams.md) for backend selection.
