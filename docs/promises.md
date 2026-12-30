# When a program disagrees with its model

## When it is red

Read the failing case from `uv run python promises/compare.py`. If the intended rule is unchanged, fix the program. Otherwise update the model in the same change.

## Change a model

In `promises/yes-to-live`, run each configuration with `java -cp ~/.local/share/tla2tools.jar tlc2.TLC -config NAME.cfg YesToLive.tla`. Each `Without*.cfg` must break its named promise. The others must pass.

In `promises/readers`, run `lean Readers.lean`. From the repository root, regenerate answers with `uv run python promises/compare.py NAME`, using the changed folder's name.
