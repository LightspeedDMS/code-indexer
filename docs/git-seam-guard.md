# Git seam guard

Server Git operations go through the configured Git backend. Use the same backend for cancellable calls.

The CI guard checks the server import graph for calls that bypass the backend. Its tests cover command classification and policy selection. Unrecognized subcommands that can modify a repository are classified as writes. A spawn whose program cannot be read statically is reported, except `[sys.executable, "-m", "<literal module>", ...]` (the server's own interpreter running a named module), which is read as not Git; `-c` code, a script path, a module chosen at runtime or another interpreter stay reported.

## Credential redaction

Redact subprocess diagnostics before formatting, truncation, or publication. The local backend passes credentials through the runtime credential helper and keeps the remote URL in Git configuration credential-free.

## Related

- [Architecture seams](architecture/seams.md)
