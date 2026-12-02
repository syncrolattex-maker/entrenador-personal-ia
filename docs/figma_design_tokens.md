# Design System Original — Stride UI Kit (Figma Foundations)

Extraído directamente del frame `Foundations` (`208:126`) y de `globalVars` en el archivo Figma `0jcDkxb9beq3g3dbfLSKTF`.

---

## 1. Colores (18 tokens oficiales en `Stride / Foundations`)

### Brand (Acento)
| Token Figma | Valor exacto | Uso |
|---|---|---|
| `brand/blaze` | `#EE5A2B` | Acento principal, puntos activos, rutas, gráficas y estados de hoy |
| `brand/blaze-deep` | `#C2421A` | Hover / contraste profundo del acento |
| `brand/blaze-tint` | `#FBE6DE` | Fondo suave de etiquetas o highlights |
| `brand/blaze-ring` | `#F3C7B6` | Halo / anillo exterior suave en estados activos |

### Ink & Grey (Texto y Jerarquía)
| Token Figma | Valor exacto | Uso |
|---|---|---|
| `ink/900` | `#111111` | Texto principal, botones oscuros, círculo día activo y pill activo |
| `ink/800` | `#1A1A1A` | Títulos secundarios oscuros |
| `ink/700` | `#2A2A2A` | Texto enfatizado |
| `ink/600` | `#333333` | Cuerpo oscuro |
| `grey/500` | `#6B6B6B` | Texto secundario, fechas de cabecera, subtítulos de lista |
| `grey/400` | `#9A9A9A` | Metadatos y etiquetas terciarias |
| `grey/300` | `#A3A3A3` | Texto apagado sobre fondo oscuro (ej. `TODAY'S WORKOUT`, subtítulo en hero oscuro) |
| `grey/200` | `#C9C9C6` | Puntos de sesiones futuras planificadas en tira semanal |

### Line & Surface
| Token Figma | Valor exacto | Uso |
|---|---|---|
| `line/default` | `#ECECEA` | Borde hairline (`1px`) de tarjetas y divisores internos |
| `line/strong` | `#E2E2E0` / `#E8E8E6` | Borde de botones circulares, avatar y barra de navegación |
| `surface/ground` | `#F5F5F4` | Background principal de pantalla |
| `surface/card` | `#FFFFFF` | Superficie de tarjetas, navegación flotante y botones circulares |
| `surface/sunken` | `#F0F0EE` | Contenedores hundidos, tracks de barras y segmented controls |
| `surface/dark` | `#111111` | Superficie oscura base |

### Gradientes & Efectos exactos (`04 · Home` · `82:2`)
- **Hero oscuro (`fill_7UM5YR`)**:
  1. `linear-gradient(160deg, rgba(29, 24, 21, 1) 0%, rgba(18, 18, 18, 1) 52%, rgba(10, 10, 10, 1) 100%)`
  2. `radial-gradient(circle at 0% 0%, rgba(122, 34, 12, 0.42) 0%, rgba(122, 34, 12, 0) 70%)`
  3. `radial-gradient(circle at 100% 100%, rgba(238, 90, 43, 0.55) 0%, rgba(238, 90, 43, 0.18) 36%, rgba(238, 90, 43, 0) 66%)`
  4. Textura noise sutil superpuesta (`TILE`).
- **Onda de ritmo (`fill_CPTRSQ`)**: `linear-gradient(135deg, #FFA463 0%, #EE5A2B 50%, #C93218 100%)`
- **Pill flotante sobre mapa oscuro (`fill_3PMP2N` + `effect_T347CH`)**: `rgba(17, 17, 17, 0.35)` + `backdrop-filter: blur(32px)`
- **Scrim inferior (`fill_N6UZTC`)**: `linear-gradient(180deg, rgba(245, 245, 244, 0) 0%, rgba(245, 245, 244, 1) 55%)`
- **Sombras**:
  - Hero oscuro (`effect_W2UXQ6`): `0px 16px 32px 0px rgba(17, 17, 17, 0.16)`
  - Nav flotante (`effect_F00C54`): `0px 8px 24px 0px rgba(17, 17, 17, 0.06)`

---

## 2. Tipografía (`Geist`)

Escala oficial extraída de `Foundations` (`208:126`) y `globalVars`:

| Estilo Figma | Peso | Tamaño | Line Height | Letter Spacing | Ejemplo / Uso |
|---|---|---|---|---|---|
| `SemiBold/104` | `600` | `104 px` | — | — | Display numérico extremo (Live / Onboarding) |
| `Regular/80` | `400` | `80 px` | — | — | Ritmo principal en vivo (`5:09`) |
| `Regular/42` | `400` | `42 px` | `1.05em` | `-3.5%` | Contador grande (`42` días a carrera / `98.4` km) |
| `Regular/30` | `400` | `30 px` | — | — | Titular onboarding (`Every mile, planned.`) |
| `Regular/26` | `400` | `26 px` | `1.15em` | `-3%` | Saludo principal (`Good morning, Alex`) |
| `Regular/24` | `400` | `24 px` | `1.10em` | `-3%` | Título de sesión en Hero (`Tempo run`) |
| `SemiBold/19` | `600` | `19 px` | `1.30em` | `-2%` | Títulos de sección destacados |
| `SemiBold/17` | `600` | `17 px` | `1.30em` | `-2%` | Encabezado de bloque (`Up next`) |
| `SemiBold/15` | `600` | `15 px` | `1.30em` | `0%` | Título de fila (`Long run`, número día activo) |
| `Medium/15` | `500` | `15 px` | `1.30em` | `0%` | Día inactivo en tira semanal, texto medio |
| `SemiBold/14` | `600` | `14 px` | `1.30em` | `0%` | Iniciales avatar (`AK`), botones |
| `Medium/13` | `500` | `13 px` | `1.30em` | `0%` | Fecha cabecera (`Thursday, 22 October`), enlace `See plan` |
| `Regular/13` | `400` | `13 px` | `1.30em` | `0%` | Subtítulos (`Sat 24 · 14.0 km · City loop`) |
| `SemiBold/12` | `600` | `12 px` | `1.30em` | `0%` | Tab activo en nav inferior y letra día hoy (`T`) |
| `Medium/12` | `500` | `12 px` | `1.30em` | `0%` | Etiquetas de días (`M T W`), tabs inactivos |
| `Medium/11` | `500` | `11 px` | `1.30em` | `+8%` | Overline uppercase (`TODAY'S WORKOUT`) |
| `Regular/10` | `400` | `10 px` | `1.30em` | `0%` | Atribución mapa (`© OpenStreetMap`) |

---

## 3. Espaciado y Geometría

### Radios (`Radius` · 6 tokens)
| Token | Valor | Uso |
|---|---|---|
| `bar` | `4 px` | Barras de progreso lineales y segmentos |
| `tile` | `14 px` | Miniaturas de mapa en filas (`Up next`, `Recent runs`) |
| `card-small` | `22 px` | Tarjetas secundarias compactas |
| `card` | `24 px` | Tarjetas estándar (`Up next`, `Heart-rate zones`, métricas) |
| `card-large` | `28 px` | Tarjetas Hero oscuras |
| `pill` | `999 px` | Tab bar flotante, píldoras activas, avatares y botones |

### Espaciados (`Spacing` · 4 tokens) y Geometría de `04 · Home`
| Token / Elemento | Medida exacta |
|---|---|
| `onboarding` | `24 px` |
| `gutter` (margen lateral de pantalla) | `20 px` (`350 px` ancho útil en viewport `390 px`) |
| `stack` | `12 px` |
| `stack-small` | `8 px` |
| Avatar circular (`82:11`) | `44 × 44 px` |
| Círculo día activo (`tira semanal`) | `36 × 36 px` |
| Punto estado día (`tira semanal`) | `4 × 4 px` |
| Hero oscuro (`82:61`) | `350 × 321.39 px` (`padding` inferior `6px 18px 18px`, `gap: 14px`) |
| Pill sobre mapa (`82:63` hijo) | `height: 28 px`, `padding: 0 10px`, `gap: 6px`, dot `6 × 6 px` |
| Nav Bar flotante (`82:135`) | `height: 64 px`, `padding: 6px`, `margin-x: 24px`, `bottom: 28px` |
