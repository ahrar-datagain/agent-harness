# Conversation history

## What the owner has typed, on all machines

After `harness history forget THREAD --apply`, other machines can still show the owner's words until they exchange updates. The original conversations stay in their source programs.

## Its settings

The installer writes `readers = ["any"]` in a new `history.toml`. Omitting `readers` allows only Claude and the terminal. This setting governs the command across all projects.

Restoring old text files can bring back secrets. If the source still has the messages, let `harness history write` rebuild missing files.
