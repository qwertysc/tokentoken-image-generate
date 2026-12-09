# TokenToken synchronous Images API

The reference is the non-streaming Images profile in [the 1Token preset](https://github.com/qwertysc/gpt_image_playground/blob/b96611fb77f2647ce79de3b712de89be30b32650/gpt-image-config.1token.json#L4-L15). Its request builder and result parser are in [openaiCompatibleImageApi.ts](https://github.com/qwertysc/gpt_image_playground/blob/b96611fb77f2647ce79de3b712de89be30b32650/src/lib/openaiCompatibleImageApi.ts#L419-L575).

| Operation | Endpoint | Body |
|---|---|---|
| Generate | `POST /v1/images/generations` | JSON |
| Edit | `POST /v1/images/edits` | Multipart form with repeated `image[]` and optional `mask` |

The default origin is `https://edge.1token-store.com`. Both POSTs use bearer authentication and request `response_format=b64_json`. The shared image fields are `model`, `prompt`, `size`, `quality`, `moderation`, and `output_format`. Send `n` for multiple images and `output_compression` for JPEG or WebP when supplied. The skill's explicit `--transparent` option requests native `background=transparent`. Masks are uploaded as supplied; use a compatible PNG mask and primary reference for masked edits.

Read the top-level `data` array in order. Each item holds `b64_json` or `url`; Base64 takes priority. Images may also be returned as data URLs. HTTP(S) image downloads use a separate unauthenticated GET. Files are written atomically under the session's `outputs/`, using unique names for independent calls.

## Timing and errors

| Configuration field | Default | Scope |
|---|---|---|
| `sync_timeout_seconds` | 600 | Generate or edit request |
| `download_network` | `auto` | Image URL GETs. `system` uses the host network, `direct` bypasses proxies for downloads, `auto` can switch to direct after a proxy transport failure |
| `download_timeout_seconds` | 30 | One image download attempt |
| `download_budget_seconds` | 120 | URL downloads across the response |
| `download_max_attempts` | 3 | Per URL, at most two attempts on one route |
| `max_download_bytes` | 100 MiB | Size limit per decoded or downloaded image |

The script sends each paid POST once. A transport failure after submission can leave the outcome unknown. URL retries apply only to transient download failures within the time and attempt budgets. Expired or denied URLs produce a download error.

With `--json`, stdout contains one result object. Success includes `ok`, `completed`, `model`, `config_path`, `data_dir`, and `outputs`. Errors after startup include `error`, `error_type`, `error_stage`, and paths to any already-saved images. Progress messages go to stderr and can be suppressed with `--quiet-progress`.
