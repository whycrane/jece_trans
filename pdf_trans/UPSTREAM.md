# Upstream provenance

Source URL: https://gitee.com/wenju288/pdf_trans

Pinned upstream commit: `0257013a096d2a1157160f6bb038d9207784a874`

Import date: 2026-08-08

Included from the upstream snapshot: the root `src/pdf_trans` core package files and formula runtime resources `src/pdf_trans/web/static/reader.js` plus the complete `src/pdf_trans/web/static/vendor/katex` directory.

Excluded from this import: the upstream Web application, database, routes, templates, task queue, CLI, and task diagnostics.

Allowed local changes are security hooks required by this host project. This
host snapshot adds bounded, metadata-first, transactional ZIP extraction;
same-origin MinerU task URL validation; redirect and environment-proxy
rejection; a shared control-stripping, secret-redacting error sanitizer used by
transport, translation, archive, and persisted failure paths; and cooperative
progress/cancellation hooks. Copied MinerU client test
fixtures use callback URLs on their configured mock origin so they exercise the
hardened same-origin contract rather than the upstream cross-origin assumption.
Formula-audit logs retain only stable repair metadata and an error-presence
flag; raw and normalized formulas plus validator error details are redacted.

The vendored KaTeX files retain their upstream MIT license in `web/static/vendor/katex/LICENSE.txt`.

No project-level license was visible in the upstream snapshot; none is invented here.
