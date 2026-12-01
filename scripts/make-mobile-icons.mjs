#!/usr/bin/env node
/**
 * Writes WARDEN's mobile icons from the same renderer as the desktop one.
 *
 * The Android project shipped with Capacitor's own blue arrow on its launch
 * background — the icon for a framework, not for this app — and Play had no
 * 512 x 512 store icon at all. Both come from `scripts/make-icon.mjs`, so the
 * phone, the store listing and the installed desktop build show one mark.
 *
 * What it writes:
 *   mobile/android/app/src/main/res/mipmap-<density>/ic_launcher.png
 *   mobile/android/app/src/main/res/mipmap-<density>/ic_launcher_round.png
 *   mobile/android/app/src/main/res/mipmap-<density>/ic_launcher_foreground.png
 *   mobile/store/android/graphics/icon-512.png
 *
 * The first two are the legacy icons Android uses below API 26, drawn as the
 * rounded tile and as a disc. The foreground is the shield alone on
 * transparency at Android's 108dp canvas, scaled to sit inside the 66dp safe
 * circle every launcher mask keeps; `values/ic_launcher_background.xml` is the
 * colour behind it, and `mipmap-anydpi-v26/` is what pairs the two.
 */
import { promises as fs } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { encodePng, render } from './make-icon.mjs'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const res = path.join(root, 'mobile/android/app/src/main/res')
const store = path.join(root, 'mobile/store/android/graphics')

// Android's density buckets. Legacy launcher icons are 48dp, the adaptive
// foreground is drawn on the 108dp canvas the mask is cut from.
const LEGACY = [
  ['mdpi', 48],
  ['hdpi', 72],
  ['xhdpi', 96],
  ['xxhdpi', 144],
  ['xxxhdpi', 192]
]
const FOREGROUND = [
  ['mdpi', 108],
  ['hdpi', 162],
  ['xhdpi', 216],
  ['xxhdpi', 324],
  ['xxxhdpi', 432]
]

// The shield covers roughly 0.155–0.848 of the canvas, so 0.85 keeps it inside
// the safe circle without leaving a hole in the middle of the mask.
const FOREGROUND_SCALE = 0.85

const written = []

async function write(file, size, options) {
  const png = encodePng(size, render(size, options))
  await fs.mkdir(path.dirname(file), { recursive: true })
  await fs.writeFile(file, png)
  written.push(`${path.relative(root, file).replaceAll('\\', '/')}  ${size}x${size}  ${png.length} bytes`)
}

for (const [density, size] of LEGACY) {
  const dir = path.join(res, `mipmap-${density}`)
  await write(path.join(dir, 'ic_launcher.png'), size, { shape: 'tile' })
  await write(path.join(dir, 'ic_launcher_round.png'), size, { shape: 'circle' })
}

for (const [density, size] of FOREGROUND) {
  const dir = path.join(res, `mipmap-${density}`)
  await write(path.join(dir, 'ic_launcher_foreground.png'), size, {
    shape: 'mark',
    scale: FOREGROUND_SCALE
  })
}

// Play's store icon: 512 x 512, the same tile the launcher shows.
await write(path.join(store, 'icon-512.png'), 512, { shape: 'tile' })

console.log(written.join('\n'))
