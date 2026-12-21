# Brand assets

The mark: a house in the shape of the Home Assistant logo (no eaves, rounded
corners) holding a speech ring whose bottom-right corner is squared off, so it
reads as a chat bubble. It is an original drawing, not the Nextcloud Talk logo.

Construction on a 512 grid: the house outline is a pentagon with a corner
radius of 46, stroked at 38. The ring has an outer radius of 102 and a wall of
34; its bottom-right quarter is a corner with a radius of 10.

| Light | Dark | |
| --- | --- | --- |
| `icon.png` (256) / `icon@2x.png` (512) | `dark_icon.png` / `dark_icon@2x.png` | Square icon |

There is no separate logo: Home Assistant uses the icon where a logo would go.

Colours, one violet family: house `#4B2888`, ring `#9D6FE3`; on dark
backgrounds house `#AD95E1`, ring `#CCABFE`.

The SVG sources are `icon.svg` and `dark_icon.svg`. Home Assistant loads the
PNGs directly from this folder (no `home-assistant/brands` PR needed) and
picks the `dark_*` variant in dark mode. Regenerate the PNGs after editing an SVG, for example
with [CairoSVG](https://cairosvg.org/):

```sh
python -c "
import cairosvg
for v in ('icon', 'dark_icon'):
    cairosvg.svg2png(url=f'{v}.svg', write_to=f'{v}.png', output_width=256, output_height=256)
    cairosvg.svg2png(url=f'{v}.svg', write_to=f'{v}@2x.png', output_width=512, output_height=512)
"
```
