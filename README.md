# PageDiet

**Measure web bloat in a build folder, compare compression savings, and pre-compress text assets offline.**

Web pages routinely ship multi-megabyte bundles, uncompressed text, duplicate assets, and production source maps—driving up load times and mobile data costs. `pagediet.py` inspects a local build or saved site folder (e.g. `dist/`) with Python's standard library only, flags bloat, estimates bandwidth cost per 1,000 visits, and optionally writes `.gz` siblings without altering original files.

[Usage](#usage) · [Example output](#example-output) · [Limitations](#limitations) · [По-русски](#ru)

## Usage

Python 3.10+, zero external dependencies. Read-only by default.

```sh
python pagediet.py ./dist
python pagediet.py ./dist --json out.json --html report.html
python pagediet.py ./dist --price-per-gb 3.0 --image-limit-kb 150
python pagediet.py ./dist --write-gz
```

### Options

| Option | Behavior |
| --- | --- |
| `--json OUT` | Write machine-readable JSON report. |
| `--html OUT` | Write self-contained offline HTML report (no external assets or JS). |
| `--write-gz` | Create `.gz` siblings (gzip level 9) for text assets where gzip saves ≥10%, leaving originals untouched. |
| `--price-per-gb N` | Egress price in USD per decimal GB ($10^9$ bytes), default `2.0`. |
| `--image-limit-kb N` | Flag raster/icon images larger than `N` KiB, default `200`. |
| `--include-node-modules` | Include `node_modules` (skipped by default; `.git` and symlinks are always skipped). |

## Example output

```text
PageDiet 0.1.0 · dist
Files: 7   Raw: 225.8 KiB   Gzip-9: 220.5 KiB (-2.4%)   Best: 220.4 KiB (-2.4%)
Cost / 1,000 visits (@ $2.00/GB): $0.4625 raw -> $0.4516 gzipped (saves $0.0109)

File                                       Raw    Gzip-9       Bz2      Lzma        Best  Flags
-----------------------------------------------------------------------------------------------
assets/hero.png                      220.0 KiB 220.1 KiB 221.4 KiB 220.1 KiB    raw(-0%)  large_image
assets/app.css                         1.3 KiB      78 B     122 B     124 B  gzip(-94%)  high_compress_gain [min~989 B]
index.html                             1.2 KiB      99 B     140 B     144 B  gzip(-92%)  high_compress_gain [min~1.1 KiB]
assets/app.js                          1.1 KiB      71 B     105 B     116 B  gzip(-94%)  high_compress_gain [min~779 B]
assets/dup1.svg                          820 B      64 B      98 B     112 B  gzip(-92%)  high_compress_gain,duplicate
assets/dup2.svg                          820 B      64 B      98 B     112 B  gzip(-92%)  high_compress_gain,duplicate
assets/app.js.map                        620 B      57 B      96 B     104 B  gzip(-91%)  high_compress_gain,source_map

Duplicates: 1 group(s), 820 B wasted:
  820 B x2: assets/dup1.svg, assets/dup2.svg

Wrote 6 .gz sibling file(s) (originals untouched).
```

## Limitations

- Minify estimates (`[min~...]`) are approximate regex-based whitespace/comment estimates for CSS/JS/HTML, not full AST parsers; actual minifier output will differ.
- `lzma` and `bz2` are measured for compression comparison; browsers over HTTP typically negotiate `gzip` or `br`/`zstd`.
- Cost per 1,000 visits assumes uncached full downloads of every file in the scanned directory at decimal GB ($10^9$ bytes).
- Skips symlinks and Windows reparse points for safety.

Tests:

```sh
python -B -m unittest discover -s tests -v
```

<a id="ru"></a>
## По-русски

**PageDiet показывает раздувание веб-сборки, сравнивает сжатие и создаёт `.gz`-копии для текстовых файлов офлайн.**

Медианные веб-страницы сегодня весят больше 2 МБ: туда попадают несжатые бандлы, дубликаты файлов, тяжёлые картинки и `.map`-файлы, что замедляет загрузку и удорожает мобильный трафик. Один файл на Python без внешних библиотек:

- Считает исходный размер, `gzip-9`, `bz2`, `lzma`, лучший коэффициент и SHA-256 для поиска дубликатов.
- Отмечает текстовые файлы (`.html`, `.css`, `.js`, `.json`, `.svg`, `.xml`, `.txt`, `.map`) с большим потенциалом сжатия, даёт грубую regex-оценку минификации CSS/JS/HTML (помечена как оценка), находит картинки тяжелее порога (по умолчанию 200 КиБ), дубликаты и `.map`-файлы в сборке.
- Считает стоимость трафика на 1000 посещений (`--price-per-gb`, по умолчанию `$2.00/GB`).
- По умолчанию ничего не меняет на диске; с флагом `--write-gz` записывает рядом `.gz` (уровень 9) для текстовых файлов, где сжатие экономит ≥10%, не трогая оригиналы.

```powershell
py pagediet.py .\dist --json out.json --html report.html
py pagediet.py .\dist --write-gz
```

[MIT License](LICENSE)
