"""
Productividad de packing a partir del audit log.

Por operario, por estación y en total, dentro de un rango de fechas:

  * órdenes cerradas (distintas), LPN distintos, unidades y líneas de esas órdenes;
  * tiempo medio por caja (de SESSION_START a BOX_CLOSED en la misma estación);
  * incidencias (filas del reporte de incidencias) y escaneos erróneos
    (SKU que no es de la orden o exceso);
  * última actividad.

Una orden cerrada dos veces (re-auditoría) cuenta una sola vez, para quien la
cerró primero. Las unidades y el LPN salen de la entrada BOX_CLOSED; en logs
antiguos que no los guardaban, de `orders.csv`.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .orders import Order

CLOSE_EVENTS = ("BOX_CLOSED", "BOX_CLOSED_SUPERVISOR_OVERRIDE")
ERROR_SCANS = ("SCAN_WRONG_SKU", "SCAN_OVER_QUANTITY")


@dataclass
class _Acc:
    orders: set[str] = field(default_factory=set)
    lpns: set[str] = field(default_factory=set)
    units: int = 0
    lines: int = 0
    durations: list[float] = field(default_factory=list)
    incidents: int = 0
    scan_errors: int = 0
    last_ts: float = 0.0

    def to_dict(self, key_name: str, key: str) -> dict:
        avg = sum(self.durations) / len(self.durations) if self.durations else None
        return {key_name: key, "ordenes": len(self.orders), "lpns": len(self.lpns), "unidades": self.units,
                "lineas": self.lines, "tiempo_medio_s": round(avg) if avg is not None else None,
                "incidencias": self.incidents, "errores_escaneo": self.scan_errors,
                "ultima_actividad": self.last_ts or None}


def build_stats(entries: list[dict], orders: dict[str, Order], date_from: float | None = None,
                date_to: float | None = None, incidents: list[dict] | None = None) -> dict:
    def in_range(ts: float) -> bool:
        return (date_from is None or ts >= date_from) and (date_to is None or ts <= date_to)

    by_op: dict[str, _Acc] = defaultdict(_Acc)
    by_st: dict[str, _Acc] = defaultdict(_Acc)
    total = _Acc()
    starts: dict[tuple[str, str], float] = {}  # (estación, orden) -> último SESSION_START
    counted: set[str] = set()

    for e in entries:
        ev, p, ts = e.get("event", ""), e.get("payload") or {}, e.get("ts", 0.0)
        station, oid = e.get("station_id", ""), p.get("order_id", "")
        if ev == "SESSION_START":
            starts[(station, oid)] = ts
            continue
        if not in_range(ts):
            continue
        op = e.get("operator") or ""
        if ev in ERROR_SCANS:
            for acc in (by_op[op] if op else None, by_st[station], total):
                if acc is not None:
                    acc.scan_errors += 1
                    acc.last_ts = max(acc.last_ts, ts)
        elif ev in CLOSE_EVENTS and oid not in counted:
            counted.add(oid)
            order = orders.get(oid)
            lpn = e.get("lpn") or (order.lpn if order else "")
            units = e.get("units")
            lines = e.get("lines")
            if units is None:
                units = sum(i.expected_qty for i in order.items.values()) if order else 0
            if lines is None:
                lines = len(order.items) if order else 0
            start = starts.get((station, oid))
            for acc in (by_op[op or "—"], by_st[station], total):
                acc.orders.add(oid)
                if lpn:
                    acc.lpns.add(lpn)
                acc.units += units
                acc.lines += lines
                if start is not None and ts >= start:
                    acc.durations.append(ts - start)
                acc.last_ts = max(acc.last_ts, ts)

    for row in incidents or []:
        by_op[row.get("operario") or "—"].incidents += 1
        by_st[row.get("estacion", "")].incidents += 1
        total.incidents += 1

    def rows(groups: dict[str, _Acc], key_name: str) -> list[dict]:
        out = [acc.to_dict(key_name, key) for key, acc in groups.items()]
        return sorted(out, key=lambda r: (-r["unidades"], -r["ordenes"], r[key_name]))

    return {"totales": total.to_dict("clave", "TOTAL"), "operarios": rows(by_op, "operario"),
            "estaciones": rows(by_st, "estacion")}
