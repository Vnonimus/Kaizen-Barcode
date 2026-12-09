# Modelos de la Etapa 2

Coloca aquí el modelo YOLOv8 entrenado como **`best.pt`** (o cambia `MODEL_PATH` en `.env`).

Al arrancar, `app/vision_pipeline.py → build_roi_locator()` decide:

| Situación | Localizador de ROI usado |
|---|---|
| `models/best.pt` existe y `ultralytics` está instalado | `YoloRoiLocator` (YOLOv8) |
| Falta el `.pt` o `ultralytics` | `GradientRoiLocator` (OpenCV clásico, "simulado") |

La UI muestra en todo momento cuál está activo ("Etapa 2 ROI: …").

## Entrenar el modelo

1. Etiqueta fotos reales de la estación (300–1000 imágenes, con celofán, reflejos, ángulos distintos)
   con una clase `barcode` (también se aceptan `label` o `etiqueta`). Exporta en formato YOLO.
2. `barcodes.yaml`:
   ```yaml
   path: datasets/barcodes
   train: images/train
   val: images/val
   names: {0: barcode}
   ```
3. Entrena partiendo de un modelo preentrenado:
   ```bash
   yolo detect train data=barcodes.yaml model=yolov8n.pt imgsz=640 epochs=80 batch=16
   ```
4. Copia `runs/detect/train/weights/best.pt` a esta carpeta y reinicia el servidor.

Si el modelo tiene otras clases (p. ej. `product`), el detector filtra por `barcode/label/etiqueta`;
si ninguna coincide, usa todas las cajas detectadas como ROI.
