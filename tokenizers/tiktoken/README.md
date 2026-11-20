# Local tiktoken encodings

The application only loads tokenizer data from this directory and never fetches
encoding files at runtime. The checked-in `o200k_base.tiktoken` vocabulary is
validated against the SHA-256 recorded in its metadata file.

Each selectable encoding requires a matching pair:

- `<name>.tiktoken`: tiktoken BPE mergeable-ranks vocabulary.
- `<name>.json`: metadata with the same `name`, `pat_str` (or
  `pat_str_parts`), `special_tokens`, and preferably the vocabulary `sha256`.

The BPE file alone is not sufficient to define an encoding: its regular
expression and special-token IDs are separate encoding metadata. Once both
files are present, reload the settings page; the encoding appears in the
`Token 计算` selector. Saving that selection applies it to new work immediately.

Example metadata shape:

```json
{
  "name": "example_encoding",
  "sha256": "<sha256 of the .tiktoken file>",
  "pat_str": "<tiktoken-compatible regex>",
  "special_tokens": {
    "<|example|>": 100000
  }
}
```

The selected encoding is an estimate. It may not match a hosted model's
tokenizer, message framing, or multimodal image accounting exactly.
