# Kasada 2026-12-22 wrapper fix

The new `ips.js` wrapper computes the string-record offset as
`O = t[count-1] + helper() ^ (count+4)`, where `helper()` is a per-delivery
pure numeric JS function. The stock decoder assumed `O = t[count-1] ^ (count+4)`
and rejected the delivery with `source does not match the j-1.2.917 decoder profile`.

`apply.py` overlays the patched `vm` files and adds the `google/pprof` module
needed by the goja runtime used to evaluate that numeric helper.

Verified locally: `/solve` returns a ~20 KB `/tl` payload, `/tl` answers
`x-kpsdk-r=1-Bw*` (verdict 7), register returns `2026`, step2 returns a token.
The prebuilt Windows binaries are attached to the `twk-solver-20261222`
release in `Everlastingness/twreg-dist-test` (`kasada.exe`, `solve-api.exe`).
