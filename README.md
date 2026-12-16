# Medidor Bluetooth (LE y clásico)

Mide RSSI, throughput, mapa de canales y PHY de un dispositivo Bluetooth desde una interfaz web local
(http://127.0.0.1:8765). Guarda cada medición en `mediciones/*.csv` y genera gráficas PNG e informe PDF.

## Requisitos

- Linux con BlueZ (las mediciones reales usan sockets HCI y piden `sudo` una vez).
- Python 3.10+.
- Sin Linux/Bluetooth se puede usar el modo `--demo` y generar informes de CSV guardados.

## Instalación

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Uso

```bash
python3 bt_meter.py                 # interfaz con mediciones reales
python3 bt_meter.py --demo          # datos simulados, sin Bluetooth ni sudo
python3 bt_meter.py --informe mediciones/X.csv               # PNG + PDF de una medición
python3 bt_meter.py --comparar mediciones/A.csv mediciones/B.csv
python3 bt_meter.py --selftest      # prueba rápida
```

Los informes se escriben en `mediciones/<nombre-del-csv>/` y no se suben al repo.
