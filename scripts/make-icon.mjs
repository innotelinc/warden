#!/usr/bin/env node
/**
 * Generates WARDEN's app icon without any image dependency.
 *
 * Draws the sigil (rounded graphite tile + mint shield frame) with 3x3
 * supersampling, encodes PNG chunks by hand, and packs multi-resolution ICO
 * entries. Windows accepts PNG-compressed ICO entries from Vista onward.
 */
import { deflateSync } from 'node:zlib'
import { promises as fs } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const buildDir = path.join(root, 'build')

const SHIELD = [
  [0.5, 0.155],
  [0.665, 0.215],
  [0.795, 0.272],
  [0.795, 0.5],
  [0.776, 0.567],
  [0.736, 0.646],
  [0.666, 0.722],
  [0.586, 0.788],
  [0.5, 0.848],
  [0.414, 0.788],
  [0.334, 0.722],
  [0.264, 0.646],
  [0.224, 0.567],
  [0.205, 0.5],
  [0.205, 0.272],
  [0.335, 0.215]
]

const INNER_SCALE = 0.62

function scalePolygon(points, scale, cx = 0.5, cy = 0.5) {
  return points.map(([x, y]) => [cx + (x - cx) * scale, cy + (y - cy) * scale])
}

const SHIELD_INNER = scalePolygon(SHIELD, INNER_SCALE, 0.5, 0.505)

function insidePolygon(x, y, points) {
  let inside = false
  for (let index = 0, previous = points.length - 1; index < points.length; previous = index++) {
    const [xi, yi] = points[index]
    const [xj, yj] = points[previous]
    if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside
  }
  return inside
}

function insideRoundedRect(x, y, left, top, right, bottom, radius) {
  if (x < left || x > right || y < top || y > bottom) return false
  const clampX = Math.min(Math.max(x, left + radius), right - radius)
  const clampY = Math.min(Math.max(y, top + radius), bottom - radius)
  const dx = x - clampX
  const dy = y - clampY
  return dx * dx + dy * dy <= radius * radius
}

const lerp = (a, b, t) => a + (b - a) * t
const mix = (a, b, t) => [lerp(a[0], b[0], t), lerp(a[1], b[1], t), lerp(a[2], b[2], t)]
const clamp01 = (value) => Math.min(1, Math.max(0, value))

const BG_TOP = [17, 24, 32]
const BG_BOTTOM = [5, 8, 11]
const MINT_TOP = [124, 243, 216]
const MINT_BOTTOM = [26, 132, 114]
const INNER_TOP = [13, 20, 27]
const INNER_BOTTOM = [6, 10, 14]

/**
 * One icon, at any size.
 *
 * `shape` is what the platform asks for: `tile` is the rounded graphite square
 * Windows and the stores use, `circle` the same art cut to a disc for Android's
 * round launcher slot, and `mark` the shield alone on transparency, which is
 * what an adaptive launcher icon wants — Android draws its own background and
 * masks the foreground, so a tile inside a tile reads as a stamp.
 * `scale` shrinks the sigil about the centre, which is how the foreground keeps
 * inside Android's 66dp safe circle of the 108dp canvas.
 */
export function render(size, { shape = 'tile', scale = 1 } = {}) {
  const samples = 3
  const data = Buffer.alloc(size * size * 4)
  const margin = size * 0.015
  const radius = shape === 'circle' ? (size - margin * 2) / 2 : size * 0.235
  const shield = scale === 1 ? SHIELD : scalePolygon(SHIELD, scale)
  const inner = scale === 1 ? SHIELD_INNER : scalePolygon(SHIELD_INNER, scale)

  for (let py = 0; py < size; py += 1) {
    for (let px = 0; px < size; px += 1) {
      let r = 0
      let g = 0
      let b = 0
      let a = 0

      for (let sy = 0; sy < samples; sy += 1) {
        for (let sx = 0; sx < samples; sx += 1) {
          const x = (px + (sx + 0.5) / samples) / size
          const y = (py + (sy + 0.5) / samples) / size

          if (shape !== 'mark' && !insideRoundedRect(x * size, y * size, margin, margin, size - margin, size - margin, radius)) {
            continue
          }
          if (shape === 'mark' && !insidePolygon(x, y, shield)) {
            continue
          }

          // The plate and the frame are the whole drawing: a sample in the frame
          // is mint, a sample on the plate is graphite with the glow behind it,
          // and a mark has nothing but its frame.
          let color
          if (shape === 'mark' || insidePolygon(x, y, shield)) {
            color = mix(MINT_TOP, MINT_BOTTOM, clamp01((y - 0.14) / 0.72))
            // Slight inner highlight where the top of the frame catches the light.
            color = mix(color, [220, 255, 247], Math.max(0, 0.18 - (y - 0.15) * 0.9))
          } else {
            color = mix(BG_TOP, BG_BOTTOM, clamp01((y - 0.06) / 0.9))

            // Soft mint glow behind the shield.
            const glowX = (x - 0.5) / 0.52
            const glowY = (y - 0.42) / 0.55
            const glow = Math.exp(-(glowX * glowX + glowY * glowY) * 1.7) * 0.22
            color = mix(color, [72, 214, 190], glow)
          }
          if (insidePolygon(x, y, inner)) {
            color = mix(INNER_TOP, INNER_BOTTOM, clamp01((y - 0.2) / 0.56))
            // A single mint spark inside the shielded area.
            const dotX = (x - 0.5) / 0.085
            const dotY = (y - 0.48) / 0.11
            const dot = Math.exp(-(dotX * dotX + dotY * dotY) * 1.6)
            color = mix(color, [79, 227, 193], clamp01(dot * 0.85))
          }

          r += color[0]
          g += color[1]
          b += color[2]
          a += 1
        }
      }

      const total = samples * samples
      const index = (py * size + px) * 4
      const coverage = a / total
      data[index] = coverage ? Math.round(r / a) : 0
      data[index + 1] = coverage ? Math.round(g / a) : 0
      data[index + 2] = coverage ? Math.round(b / a) : 0
      data[index + 3] = Math.round(coverage * 255)
    }
  }

  return data
}

// `#0B0E12`, the colour `values/ic_launcher_background.xml` paints behind the
// adaptive icon, so the launch screen and the first frame agree.
const SPLASH_BG = [11, 14, 18]
const GLOW = [72, 214, 190]

/**
 * The sigil painted onto a full-bleed background.
 *
 * `glow` lifts the background behind the mark with the same mint halo the tile
 * carries. The launch screens turn it off: a launch screen has to be the colour
 * the window already paints, and a halo there would read as a smudge when the
 * first frame arrives.
 */
function composeMark(width, height, { edge, left, top, glow = 0 }) {
  const mark = render(edge, { shape: 'mark' })
  const data = Buffer.alloc(width * height * 4)
  const centerX = left + edge / 2
  const centerY = top + edge / 2
  const radius = edge * 0.8

  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      let color = SPLASH_BG
      if (glow) {
        const glowX = (x + 0.5 - centerX) / radius
        const glowY = (y + 0.5 - centerY) / radius
        color = mix(color, GLOW, Math.exp(-(glowX * glowX + glowY * glowY) * 1.7) * glow)
      }
      const index = (y * width + x) * 4
      data[index] = Math.round(color[0])
      data[index + 1] = Math.round(color[1])
      data[index + 2] = Math.round(color[2])
      data[index + 3] = 255
    }
  }

  for (let y = 0; y < edge; y += 1) {
    for (let x = 0; x < edge; x += 1) {
      const source = (y * edge + x) * 4
      const alpha = mark[source + 3] / 255
      if (!alpha) continue
      const target = ((top + y) * width + left + x) * 4
      for (let channel = 0; channel < 3; channel += 1) {
        data[target + channel] = Math.round(mark[source + channel] * alpha + data[target + channel] * (1 - alpha))
      }
    }
  }

  return data
}

/**
 * A launch screen, at the size the device will draw it.
 *
 * Android paints `@drawable/splash` as the window background, so the bitmap is
 * the whole screen rather than a logo over a background colour, and every
 * density needs its own size. The mark is drawn on a canvas half the short edge
 * wide — a third of the screen once the shield's own margin is taken off — which
 * is the same art iOS's `Splash.imageset` carries.
 */
export function renderSplash(width, height) {
  const edge = Math.round(Math.min(width, height) / 2)
  return composeMark(width, height, {
    edge,
    left: Math.round((width - edge) / 2),
    top: Math.round((height - edge) / 2)
  })
}

/**
 * Play's feature graphic, the banner above a store listing's screenshots.
 *
 * The same mark on the same background, at the size Play asks for: 1024 x 500,
 * no transparency. It carries no text of its own because Play crops this banner
 * to fit each placement and prints the app name and icon over it, so a line of
 * copy here would be cut out of some placements and repeated in the rest.
 */
export function renderFeatureGraphic(width = 1024, height = 500) {
  const edge = Math.round(height * 0.84)
  return composeMark(width, height, {
    edge,
    left: Math.round((width - edge) / 2),
    top: Math.round((height - edge) / 2),
    glow: 0.22
  })
}

// ------------------------------------------------------------------ PNG
const CRC_TABLE = (() => {
  const table = new Int32Array(256)
  for (let n = 0; n < 256; n += 1) {
    let c = n
    for (let k = 0; k < 8; k += 1) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    }
    table[n] = c
  }
  return table
})()

function crc32(buffer) {
  let crc = -1
  for (let index = 0; index < buffer.length; index += 1) {
    crc = CRC_TABLE[(crc ^ buffer[index]) & 0xff] ^ (crc >>> 8)
  }
  return (crc ^ -1) >>> 0
}

function chunk(type, payload) {
  const length = Buffer.alloc(4)
  length.writeUInt32BE(payload.length, 0)
  const typeBuffer = Buffer.from(type, 'ascii')
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(Buffer.concat([typeBuffer, payload])), 0)
  return Buffer.concat([length, typeBuffer, payload, crc])
}

export function encodePng(width, height, rgba) {
  const signature = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(width, 0)
  ihdr.writeUInt32BE(height, 4)
  ihdr[8] = 8
  ihdr[9] = 6
  ihdr[10] = 0
  ihdr[11] = 0
  ihdr[12] = 0

  const stride = width * 4
  const raw = Buffer.alloc((stride + 1) * height)
  for (let y = 0; y < height; y += 1) {
    raw[y * (stride + 1)] = 0
    rgba.copy(raw, y * (stride + 1) + 1, y * stride, y * stride + stride)
  }

  return Buffer.concat([
    signature,
    chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0))
  ])
}

function encodeIco(entries) {
  const header = Buffer.alloc(6)
  header.writeUInt16LE(0, 0)
  header.writeUInt16LE(1, 2)
  header.writeUInt16LE(entries.length, 4)

  let offset = 6 + entries.length * 16
  const directory = []
  for (const entry of entries) {
    const record = Buffer.alloc(16)
    record[0] = entry.size >= 256 ? 0 : entry.size
    record[1] = entry.size >= 256 ? 0 : entry.size
    record[2] = 0
    record[3] = 0
    record.writeUInt16LE(1, 4)
    record.writeUInt16LE(32, 6)
    record.writeUInt32LE(entry.png.length, 8)
    record.writeUInt32LE(offset, 12)
    directory.push(record)
    offset += entry.png.length
  }

  return Buffer.concat([header, ...directory, ...entries.map((entry) => entry.png)])
}

// Imported by scripts/make-mobile-icons.mjs, which writes the Android and store
// icons from the same renderer; only a direct run writes the desktop artifacts.
const invokedDirectly = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)

if (invokedDirectly) {
  const sizes = [16, 24, 32, 48, 64, 128, 256]
  const entries = sizes.map((size) => ({ size, png: encodePng(size, size, render(size)) }))

  await fs.mkdir(buildDir, { recursive: true })
  await fs.writeFile(path.join(buildDir, 'icon.ico'), encodeIco(entries))
  await fs.writeFile(path.join(buildDir, 'icon.png'), encodePng(512, 512, render(512)))
  await fs.writeFile(path.join(buildDir, 'icon-256.png'), encodePng(256, 256, render(256)))

  const ico = await fs.stat(path.join(buildDir, 'icon.ico'))
  const png = await fs.stat(path.join(buildDir, 'icon.png'))
  console.log(`icon.ico  ${ico.size} bytes · ${sizes.join(', ')}`)
  console.log(`icon.png  ${png.size} bytes · 512x512`)
}
