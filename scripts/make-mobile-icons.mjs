#!/usr/bin/env node
/**
 * Writes WARDEN's mobile graphics from the same renderer as the desktop icon.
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
 *   mobile/android/app/src/main/res/drawable-<bucket>/splash.png
 *   mobile/store/android/graphics/icon-512.png
 *   mobile/store/android/graphics/feature-graphic-1024x500.png
 *
 * The first two are the legacy icons Android uses below API 26, drawn as the
 * rounded tile and as a disc. The foreground is the shield alone on
 * transparency at Android's 108dp canvas, scaled to sit inside the 66dp safe
 * circle every launcher mask keeps; `values/ic_launcher_background.xml` is the
 * colour behind it, and `mipmap-anydpi-v26/` is what pairs the two. The splashes
 * are whole screens, because `AppTheme.NoActionBarLaunch` paints one as the
 * window background, so each one is a size Android asks for rather than a scale.
 */
import { promises as fs } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { encodePng, render, renderFeatureGraphic, renderSplash } from './make-icon.mjs'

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

// The splash set Capacitor generated, kept at exactly those sizes so nothing in
// `android/app` has to change: `drawable/` is what a device without a density
// bucket falls back to, and the land/port pairs cover rotation.
const SPLASHES = [
  ['drawable', 480, 320],
  ['drawable-land-mdpi', 480, 320],
  ['drawable-land-hdpi', 800, 480],
  ['drawable-land-xhdpi', 1280, 720],
  ['drawable-land-xxhdpi', 1600, 960],
  ['drawable-land-xxxhdpi', 1920, 1280],
  ['drawable-port-mdpi', 320, 480],
  ['drawable-port-hdpi', 480, 800],
  ['drawable-port-xhdpi', 720, 1280],
  ['drawable-port-xxhdpi', 960, 1600],
  ['drawable-port-xxxhdpi', 1280, 1920]
]

// The shield covers roughly 0.155–0.848 of the canvas, so 0.85 keeps it inside
// the safe circle without leaving a hole in the middle of the mask.
const FOREGROUND_SCALE = 0.85

const written = []

async function write(file, width, height, data) {
  const png = encodePng(width, height, data)
  await fs.mkdir(path.dirname(file), { recursive: true })
  await fs.writeFile(file, png)
  written.push(`${path.relative(root, file).replaceAll('\\', '/')}  ${width}x${height}  ${png.length} bytes`)
}

for (const [density, size] of LEGACY) {
  const dir = path.join(res, `mipmap-${density}`)
  await write(path.join(dir, 'ic_launcher.png'), size, size, render(size, { shape: 'tile' }))
  await write(path.join(dir, 'ic_launcher_round.png'), size, size, render(size, { shape: 'circle' }))
}

for (const [density, size] of FOREGROUND) {
  const dir = path.join(res, `mipmap-${density}`)
  await write(path.join(dir, 'ic_launcher_foreground.png'), size, size, render(size, {
    shape: 'mark',
    scale: FOREGROUND_SCALE
  }))
}

for (const [bucket, width, height] of SPLASHES) {
  await write(path.join(res, bucket, 'splash.png'), width, height, renderSplash(width, height))
}

// Play's store graphics: the 512 x 512 icon, the same tile the launcher shows,
// and the 1024 x 500 feature graphic that sits above the listing's screenshots.
await write(path.join(store, 'icon-512.png'), 512, 512, render(512, { shape: 'tile' }))
await write(path.join(store, 'feature-graphic-1024x500.png'), 1024, 500, renderFeatureGraphic(1024, 500))

console.log(written.join('\n'))
