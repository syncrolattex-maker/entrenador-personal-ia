# Auditoría Comparativa: Figma (Stride) vs AaronFit Actual

Comparación visual y estructural basada en las capturas reales del archivo Figma `0jcDkxb9beq3g3dbfLSKTF` y la ejecución actual de AaronFit (`http://127.0.0.1:8000`) en **Escritorio (`1280×800`)** y **Móvil (`390×844`)**.

---

## 1. Matriz Comparativa por Pantalla

| Pantalla AaronFit | Frame Figma Equivalente | Estado | Diferencias clave concretas |
|---|---|---|---|
| **Inicio** (`/inicio`) | `04 · Home` (`82:2`) | **Coincide parcialmente** | **Móvil**: AaronFit añade una barra superior extra con logo `AARONFIT STRIDE` + `• AARÓN` que empuja hacia abajo el saludo (`Buenas tardes, Aarón`). En el Hero oscuro, la etiqueta `Garmin FIT` se solapa ligeramente con la línea naranja decorativa de ruta, y falta la miniatura real del mapa oscuro de ruta; debajo del Hero aparece la tarjeta oscura de Gemini (`ESTADO DEPORTIVO & IA GEMINI`) que no existe en Figma y queda tapada por la nav flotante al hacer scroll inicial. En *Up next* (en el panel lateral/inferior), AaronFit usa texto de plan semanal en lugar de filas con miniatura de mapa `tile (14px)`. **Escritorio**: Figma no tiene versión desktop; AaronFit usa 3 columnas (perfil+gear / hero+IA / tendencia+plan), lo cual es una adaptación funcional correcta pero visualmente más densa que el aire de Figma. |
| **Plan** (`/plan`) | `06 · Week view` (`90:2`) + `07 · Full plan` (`89:2`) | **Coincide parcialmente** | AaronFit conserva la tarjeta oscura semanal, los días L–D y la barra de progreso, pero cada fila de día en AaronFit tiene múltiples badges (`FUERZA`, `OPCIONAL`, `No realizado · 0 carga`) y 3 botones grandes debajo (`Ver / Iniciar`, `Garmin`, `Cancelar`), aumentando mucho la altura vertical frente al timeline limpio con línea conectora vertical y tarjeta oscura única expandida del día actual de `06 · Week view`. Además falta el toggle superior `Semana / Plan completo` al estilo segmented pill de Figma. |
| **Historial** (`/historial`) | `16 · Run history` (`100:2`) | **No coincide / Necesita adaptación** | Figma presenta un calendario mensual de círculos (`Done`, `Today`, `Planned`) sobre tarjeta blanca `24px` + lista *Recent runs* con minimapas `tile (14px)`. En AaronFit, `/historial` además quedó atascado en `"Cargando historial de actividades..."` en la captura local (pese a `/api/activities` responder `200`), impidiendo ver la lista renderizada. |
| **Análisis** (`/analisis`) | `15 · Progress` (`119:2`) + `05 · Readiness` (`126:2`) | **Coincide parcialmente** | AaronFit incluye el bloque superior oscuro de volumen 14d, distribución y anillo semanal, más los gráficos Recharts de Fitness & Freshness, Sueño, Pasos y HRV (que aportan mucho más valor que `15 · Progress`). Sin embargo, en la parte superior móvil, el título `Entrenamiento y Summit` + 3 tarjetas apiladas (`Volumen 14 días`, `Distribución`, `Anillo semanal`) ocupan demasiada altura antes de llegar a los gráficos, y `Comparativa por Periodos` / `Eficiencia Aeróbica` tardaron o quedaron en `"Cargando..."`. |
| **Detalle de actividad** (`/actividad/25175107205`) | `12 · Run summary` (`118:2`) | **Coincide parcialmente** | AaronFit abre un modal completo muy rico (mapa Leaflet Voyager, gráfico Recharts de elevación + streams, splits, análisis profundo, RPE). Visualmente, en `12 · Run summary` la cabecera es limpia (`X` + compartir, overline + titular grande + mapa con pill flotante `km | tiempo` y 3 métricas limpias debajo). En AaronFit la densidad de secciones es mucho mayor (adecuada para análisis avanzado), pero se detectaron 2 defectos concretos: la línea `"Media"` del gráfico de barras de intervalos solapa las etiquetas de ritmo, y hay secuencias unicode sin escapar (`00f3`, `00e1`) en el texto de lectura estructurada. |
| **Perfil / Material** | `17 · Profile` (`127:2`) | **No existe equivalente separado** | En AaronFit el perfil y el material (`Gear`) están integrados en la columna izquierda de Inicio (desktop) o en `/perfil`, mientras que Figma tiene una pantalla dedicada `17 · Profile` con anillo de desgaste de zapatillas y `Personal bests`. |

### Referencias visuales capturadas
- **Figma**: `docs/figma_refs/figma_04_home.png`, `figma_05_readiness.png`, `figma_06_week_view.png`, `figma_07_full_plan.png`, `figma_12_run_summary.png`, `figma_15_progress.png`, `figma_16_run_history.png`, `figma_17_profile.png`, `figma_foundations.png`.
- **AaronFit Desktop (`1280×800`)**: `docs/figma_refs/aaronfit_desktop_inicio.png`, `aaronfit_desktop_plan.png`, `aaronfit_desktop_historial.png`, `aaronfit_desktop_analisis.png`, `aaronfit_desktop_actividad.png`.
- **AaronFit Móvil (`390×844`)**: `docs/figma_refs/aaronfit_mobile_inicio.png`, `aaronfit_mobile_plan.png`, `aaronfit_mobile_historial.png`, `aaronfit_mobile_analisis.png`, `aaronfit_mobile_actividad.png`.

---

## 2. Adaptación a AaronFit (Funcionalidades propias sin equivalente en Figma)

Para no perder ninguna capacidad real de AaronFit al acercar la UI a Figma:
1. **IA Coach Gemini (`ESTADO DEPORTIVO & IA GEMINI`)**: mantenerla en Inicio como una tarjeta secundaria debajo de *Up next* (o colapsable en móvil) usando superficie `#FFFFFF` o `#111111` con `borderRadius: 24px` (`card`), en lugar de competir directamente con el Hero del entrenamiento de hoy.
2. **Garmin Connect Sync & Estado**: integrar el botón de sincronización como botón circular `44 × 44 px` junto al avatar en la cabecera móvil (como ya aparece en parte) y pill compacta en desktop.
3. **Fuerza Opcional (Strava Strength) + Ciclismo**: conservar el icono/badge discreto en las filas de *Up next* y *Plan* respetando `brand/blaze-tint` (`#FBE6DE`) y `ink/900` (`#111111`).
4. **Gráficos Recharts + Sistema Motion 1 + Mapas Leaflet**: conservar intactos `static/shadcn-charts.js`, `static/chart-animations.js` y `flyover-3d.js`.

---

## 3. Propuesta Detallada de Implementación — Primera Pantalla: `Inicio` (`04 · Home` · `82:2`)

### A. Orden y estructura exacta en Móvil (`390 px`, `gutter: 20 px`, ancho útil `350 px`)
1. **Cabecera superior (`layout_IQ4BNH`)**:
   - **Cambio clave**: en móvil, ocultar o compactar la barra superior redundante `AARONFIT STRIDE` para que la cabecera de saludo quede limpia en la parte superior (como en `figma_04_home.png`), manteniendo el acceso de sincronización Garmin junto al avatar.
   - **Izquierda**: fecha (`13px / 500 / #6B6B6B`) + saludo (`26px / 400 / -0.03em / 1.15 / #111111`), `gap: 2px`.
   - **Derecha**: botón circular Sync (`44 × 44 px`, `#FFFFFF`, borde `1px solid #E8E8E6`) + Avatar (`44 × 44 px`, `#FFFFFF`, borde `1px solid #E8E8E6`, `14px / 600`).
2. **Tira semanal L–D (`layout_PMIORD`)**:
   - 7 columnas iguales (`gap` uniforme), letra de día (`12px / 500 / #6B6B6B`, hoy `600 / #111111`), círculo activo `36 × 36 px` (`#111111` con texto `#FFFFFF`), punto inferior `4 × 4 px` (`#111111` hecho, `#EE5A2B` hoy, `#C9C9C6` planificado).
3. **Tarjeta Hero oscura (`82:61`, `321 px` altura aprox., `borderRadius: 28px`)**:
   - Aplicar exactamente `fill_7UM5YR` (base `#1D1815 → #121212 → #0A0A0A` + doble radial glow + sombra `0px 16px 32px rgba(17,17,17,0.16)`).
   - **Zona superior**: pill flotante `Hoy · <hora/tipo>` (`height: 28px`, `padding: 0 10px`, `rgba(17,17,17,0.35)` + `blur(32px)`, dot `6×6px` `#EE5A2B`), y evitar que la etiqueta `Garmin FIT` toque el trazado SVG de ruta (`padding-top` / zona segura).
   - **Zona media (`padding: 6px 18px 18px`, `gap: 14px`)**: overline (`11px / 500 / +0.08em / #A3A3A3`), título (`24px / 400 / -0.03em / 1.1 / #FFFFFF`), subtítulo (`13px / 400 / #A3A3A3`) + botón circular blanco Play (`52–56 px`).
   - **Zona inferior**: onda continua de intensidad con gradiente `linear-gradient(135deg, #FFA463 0%, #EE5A2B 50%, #C93218 100%)`.
4. **Bloque `Próximos` (`Up next`) + `Ver plan` (`See plan`)**:
   - Cabecera (`17px / 600 / -0.02em` + enlace `13px / 500 / #6B6B6B`).
   - Tarjeta blanca única (`#FFFFFF`, `border: 1px solid #ECECEA`, `borderRadius: 24px`) con 2 filas separadas por `1px solid #ECECEA`, cada fila con miniatura `48×48px` (`borderRadius: 14px`) + título `15px / 600` + subtítulo `13px / 400 / #6B6B6B` + chevron `>`.
5. **Módulos propios de AaronFit (debajo de `Up next`)**:
   - Tarjeta **IA Coach Gemini** + **Bienestar & Recuperación** + **KPIs / Material** con `padding-bottom: 104px` para que la nav bar flotante nunca tape contenido al inicio.
6. **Navegación inferior flotante (`82:135`)**:
   - Scrim inferior `120px` (`rgba(245,245,244,0) → #F5F5F4`), cápsula flotante `height: 64px`, `padding: 6px`, `borderRadius: 999px`, `#FFFFFF`, `1px solid #E8E8E6`, pill activo `#111111`.

### B. Adaptación en Escritorio (`≥ 1024 px`)
- Mantener la rejilla de 3 columnas actual (`Perfil + Material` | `Hero + IA + Bienestar` | `Tendencia + Plan Semanal`), aplicando los mismos tokens exactos de tipografía (`26px / 400` saludo, `24px / 400` título hero), radios (`28px` hero, `24px` tarjetas, `14px` miniaturas) y gradientes/sombras de `Foundations`, evitando que la nav top compita con el saludo.

---

## 4. Archivos de AaronFit a modificar en la futura fase de implementación

1. [index.html](file:///c:/Users/USUARIO/Downloads/entrenador-personal_-fuerza-y-carrera/static/index.html) — Reordenar cabecera móvil/tira semanal en `#tab-dashboard`, ajustar slots del Hero y bloque `Up next`, y asegurar padding inferior bajo la tab bar.
2. [theme-stitch.css](file:///c:/Users/USUARIO/Downloads/entrenador-personal_-fuerza-y-carrera/static/theme-stitch.css) — Alinear tokens exactos de `Foundations` (`#111111`, `#6B6B6B`, `#A3A3A3`, `#ECECEA`, `#F0F0EE`, radios `28px`/`24px`/`14px`, escala `Geist` `26px`/`24px`/`17px`/`15px`/`13px`/`11px` y gradientes/sombras exactas del Hero y nav flotante).
3. [style.css](file:///c:/Users/USUARIO/Downloads/entrenador-personal_-fuerza-y-carrera/static/style.css) — Limpiar reglas heredadas que solapan la barra móvil superior o introducen espaciados distintos a `20px` gutter / `12px` stack.
4. [app.js](file:///c:/Users/USUARIO/Downloads/entrenador-personal_-fuerza-y-carrera/static/app.js) — Ajustar únicamente el marcado HTML inyectado en el Hero de hoy, tira semanal y bloque *Up next* (sin tocar cálculos, APIs ni lógica Garmin).
5. [sw.js](file:///c:/Users/USUARIO/Downloads/entrenador-personal_-fuerza-y-carrera/static/sw.js) — Actualizar versión de caché cuando se implementen los cambios.
