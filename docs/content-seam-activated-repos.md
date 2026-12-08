# Activated working copies and the content seam

An activated working copy uses `<activated_repos_dir>/<user>/<alias>` as its
address. With a local content backend, this is a directory on the server pod.
With delegated content, the working copy lives at the same address on the
content service's storage. Clone and Git operations resolve through their
respective backends, and file tools use the content source and writer for the
copy. The server pod can keep the index state for the copy. See
[working-copy lifecycle](../src/code_indexer/server/repositories/activated_working_copy.py)
and [content source selection](architecture/seams.md#callers-hold-a-source).

A composite activation has one working copy per member. For a delegated
composite, the member names come from the activation's `discovered_repos`
registry data. [Composite listings](../src/code_indexer/server/services/composite_content.py)
read a fresh manifest for each member, pruning Git and index directories.
The member path must be a single directory name. A missing member or a failed
backend read surfaces as a listing error.
