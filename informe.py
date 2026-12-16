"""Gráficas PNG, informe PDF y comparación de mediciones a partir de los CSV de bt_meter.py."""
import csv, os, re, time

BLUE, AMBER, GREEN = "#23557A", "#C98500", "#4E7A3A"
SERIES = [BLUE, AMBER, GREEN, "#7A3B69", "#3B8C8C", "#8C5A2B"]  # una por medición al comparar
A4 = (8.27, 11.69)


def chan_mhz(tipo, k):
    """Canal -> MHz. LE: canal de datos 0..36 (2402/2426/2480 son de advertising). Clásico: 0..78."""
    if tipo == "Clásico":
        return 2402 + k
    return 2404 + 2 * k if k <= 10 else 2428 + 2 * (k - 11)


def unit(tipo):
    """En clásico, HCI Read RSSI no da dBm sino dB respecto del Golden Receive Power Range (0 = dentro del rango)."""
    return "dB rel." if tipo == "Clásico" else "dBm"


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"figure.dpi": 150, "font.size": 10, "axes.grid": True, "grid.alpha": .3})
    return plt


def load(path):
    import numpy as np
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{os.path.basename(path)} todavía no tiene muestras.")
    num = lambda k: np.array([float(r[k]) if r.get(k) else np.nan for r in rows])
    labels = [r["etiqueta"] or "Sin etiqueta" for r in rows]
    nmap = max(len(r["mapa_canales"]) for r in rows) or 37
    r0 = rows[0]
    tipo = r0.get("tipo") or "LE"  # los CSV anteriores al soporte clásico son todos LE
    return {"path": path, "rows": rows, "t": num("tiempo_s"), "rssi": num("rssi_dbm"), "thr": num("throughput_kbps"),
            "pct": num("canales_usados") / nmap * 100, "labels": labels, "groups": list(dict.fromkeys(labels)),
            "tipo": tipo, "unit": unit(tipo), "nmap": nmap, "mac": r0["dispositivo"], "adapter": r0["adaptador"],
            "start": r0["hora"], "date": os.path.basename(path)[:8],
            "name": f"{r0['adaptador']}, {tipo}, {r0['dispositivo']}, {r0['hora']}"}


def per_label(s, key):
    """{etiqueta: valores sin NaN} en orden de aparición."""
    import numpy as np
    out = {}
    for g in s["groups"]:
        v = s[key][[l == g for l in s["labels"]]]
        out[g] = v[~np.isnan(v)]
    return out


def stats(s):
    import numpy as np
    rs, th, pc = per_label(s, "rssi"), per_label(s, "thr"), per_label(s, "pct")
    f = lambda v, fn, d=1: f"{fn(v):.{d}f}" if len(v) else "--"
    return [[g, str(sum(l == g for l in s["labels"])), f(rs[g], np.mean), f(rs[g], lambda v: np.std(v, ddof=1)) if len(rs[g]) > 1 else "--",
             f(rs[g], np.min, 0), f(rs[g], np.max, 0), f(th[g], np.mean), f(pc[g], np.mean, 0) + " %"] for g in s["groups"]]


def stats_head(u):
    return ["Etiqueta", "Muestras", f"RSSI medio\n({u})", "Desvío\n(dB)", f"Mín.\n({u})", f"Máx.\n({u})",
            "Throughput\n(kbit/s)", "Canales\nen uso"]


def pathloss(s):
    """Ajuste log-distancia con las etiquetas que son exactamente una distancia ("1 m", "2,5 m").
    Devuelve (n, rssi_1m, distancias, rssi_medios) o None si hay menos de dos distancias."""
    import numpy as np
    pts = []
    for g, v in per_label(s, "rssi").items():
        m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*m\s*", g)
        if m and len(v) and float(m[1].replace(",", ".")) > 0:
            pts.append((float(m[1].replace(",", ".")), v.mean()))
    if len({d for d, _ in pts}) < 2:
        return None
    d, p = np.array(pts).T
    slope, a = np.polyfit(np.log10(d), p, 1)
    return -slope / 10, a, d, p


def _marks(ax, s):
    t, labels = s["t"], s["labels"]
    for i in range(len(labels)):
        if i == 0 or labels[i] != labels[i - 1]:
            if i:
                ax.axvline(t[i], ls="--", c="grey", lw=.8)
            ax.text(t[i], .97, " " + labels[i], transform=ax.get_xaxis_transform(), va="top", fontsize=8,
                    color="#333", bbox=dict(fc="white", ec="none", alpha=.75, pad=1))


def _pathloss_plot(ax, fits, u):
    import numpy as np
    ds = set()
    for (name, (n, a, d, p)), c in zip(fits, SERIES):
        x = np.geomspace(d.min(), d.max(), 50)
        ax.semilogx(d, p, "o", c=c)
        ax.semilogx(x, a - 10 * n * np.log10(x), c=c, label=f"{name}: n = {n:.2f}, RSSI(1 m) = {a:.1f} {u}")
        ds |= set(d)
    ax.set_xticks(sorted(ds), [f"{v:g}" for v in sorted(ds)])
    ax.minorticks_off()
    ax.set(xlabel="Distancia (m)", ylabel=f"RSSI medio ({u})", title="Pérdida de trayecto: RSSI = RSSI(1 m) − 10·n·log10(d)")
    ax.legend(fontsize=8)


def figures(s):
    """Lista de (archivo, figura) de una medición."""
    import numpy as np
    from matplotlib.colors import ListedColormap
    plt = _plt()
    figs = []
    for key, name, color, ylabel in (("rssi", "rssi_tiempo.png", BLUE, f"RSSI ({s['unit']})"),
                                     ("thr", "throughput_tiempo.png", GREEN, "Throughput (kbit/s)")):
        fig, ax = plt.subplots(figsize=(8, 3.5))
        ax.plot(s["t"], s[key], c=color, lw=1.2)
        ax.set(xlabel="Tiempo (s)", ylabel=ylabel)
        _marks(ax, s)
        figs.append((name, fig))

    n, t = s["nmap"], s["t"]
    maps = np.array([[int(c) for c in r["mapa_canales"]] if r["mapa_canales"] else [np.nan] * n for r in s["rows"]], float)
    fig, ax = plt.subplots(figsize=(8, 4.5 if n > 37 else 4))
    ax.imshow(maps.T, aspect="auto", origin="lower", interpolation="nearest", vmin=0, vmax=1,
              cmap=ListedColormap([AMBER, BLUE]), extent=(t[0] - .5, t[-1] + .5, -.5, n - .5))
    step = 8 if n > 37 else 4
    ax.set_yticks(range(0, n, step), [f"{k} ({chan_mhz(s['tipo'], k)} MHz)" for k in range(0, n, step)], fontsize=8)
    ax.set(xlabel="Tiempo (s)", ylabel="Canal" if n > 37 else "Canal de datos",
           title=f"Mapa de canales {'AFH' if n > 37 else 'LE'} (azul: en uso, ámbar: excluido)")
    ax.grid(False)
    _marks(ax, s)
    figs.append(("mapa_canales.png", fig))

    data = {g: v for g, v in per_label(s, "rssi").items() if len(v)}
    if data:
        fig, ax = plt.subplots(figsize=(8, 3.5))
        ax.boxplot(list(data.values()), tick_labels=list(data.keys()))
        ax.set(ylabel=f"RSSI ({s['unit']})", title="RSSI por etiqueta")
        figs.append(("rssi_por_etiqueta.png", fig))

    pl = pathloss(s)
    if pl:
        fig, ax = plt.subplots(figsize=(8, 3.5))
        _pathloss_plot(ax, [("Medición", pl)], s["unit"])
        figs.append(("perdida_trayecto.png", fig))
    return figs


def _text_page(pdf, title, lines, tables):
    """Página A4 con título, líneas de texto y tablas [(encabezado, filas)]."""
    plt = _plt()
    fig = plt.figure(figsize=A4)
    fig.text(.08, .94, title, fontsize=18, weight="bold")
    y = .9
    for ln in lines:
        fig.text(.08, y, ln, fontsize=10.5)
        y -= .025
    for head, body in tables:
        h = .03 * (len(body) + 1)
        ax = fig.add_axes((.06, y - .02 - h, .88, h))
        ax.axis("off")
        w0 = min(.42, max(.14, .011 * max(len(r[0]) for r in body)))  # primera columna según su texto
        tb = ax.table(cellText=body, colLabels=head, loc="upper center", cellLoc="right", colLoc="right",
                      colWidths=[w0] + [(1 - w0) / (len(head) - 1)] * (len(head) - 1))
        tb.auto_set_font_size(False)
        tb.set_fontsize(8)
        for (r, c), cell in tb.get_celld().items():
            cell.set_edgecolor("#B9C1B8")
            cell.set_linewidth(.5)
            if r == 0:
                cell.set_text_props(weight="bold")
                cell.set_height(cell.get_height() * 2)
            if c == 0:
                cell.get_text().set_horizontalalignment("left")
        y -= h + .05
    pdf.savefig(fig)
    plt.close(fig)


def _save(figs, out, pdf_name, title, lines, tables):
    from matplotlib.backends.backend_pdf import PdfPages
    plt = _plt()
    os.makedirs(out, exist_ok=True)
    files = []
    with PdfPages(os.path.join(out, pdf_name), metadata={"Title": title}) as pdf:
        _text_page(pdf, title, lines, tables)
        for name, fig in figs:
            fig.tight_layout()
            fig.savefig(os.path.join(out, name))
            pdf.savefig(fig)
            plt.close(fig)
            files.append(name)
    return files + [pdf_name]


def report(csv_path):
    """PNG + informe.pdf en una carpeta con el nombre del CSV. Devuelve (carpeta, archivos)."""
    s = load(csv_path)
    pl = pathloss(s)
    dur = s["t"][-1]
    lines = [f"Dispositivo: {s['mac']}   Tipo: {'Bluetooth clásico (BR/EDR)' if s['tipo'] == 'Clásico' else 'Bluetooth Low Energy'}",
             f"Adaptador: {s['adapter']}   Inicio: {s['date'][6:8]}/{s['date'][4:6]}/{s['date'][:4]} {s['start']}   "
             f"Duración: {int(dur // 60)}:{int(dur % 60):02d}   Muestras: {len(s['rows'])} (1 por segundo)",
             "Throughput: " + ("eco L2CAP (ida y vuelta)" if s["tipo"] == "Clásico" else "escritura GATT sin respuesta, o lectura si no hay"),
             f"Canales: {'mapa AFH de 79 canales de 1 MHz' if s['tipo'] == 'Clásico' else 'mapa LE de 37 canales de datos de 2 MHz'}", ""]
    if s["tipo"] == "Clásico":
        lines[-1:-1] = ["RSSI relativo (dB rel.): dB respecto del rango de potencia ideal del controlador (Golden Receive",
                        "Power Range). 0 = dentro del rango; negativo = esos dB por debajo; positivo = por encima. No son dBm."]
    if pl:
        lines += [f"Pérdida de trayecto (log-distancia): n = {pl[0]:.2f}, RSSI a 1 m = {pl[1]:.1f} {s['unit']}", ""]
    lines.append("Estadísticas por etiqueta:")
    out = os.path.splitext(csv_path)[0]
    return out, _save(figures(s), out, "informe.pdf", "Informe de medición Bluetooth", lines, [(stats_head(s["unit"]), stats(s))])


def compare(csv_paths, out_root):
    """Gráficas comparadas + comparacion.pdf de varias mediciones. Devuelve (carpeta, archivos)."""
    import numpy as np
    plt = _plt()
    ss = [load(p) for p in csv_paths]
    groups = list(dict.fromkeys(g for s in ss for g in s["groups"]))
    figs = []
    w = .8 / len(ss)
    u = " / ".join(dict.fromkeys(s["unit"] for s in ss))
    for key, name, ylabel, title in (("rssi", "rssi_comparado.png", f"RSSI ({u})", "RSSI medio ± desvío por etiqueta"),
                                     ("thr", "throughput_comparado.png", "Throughput (kbit/s)", "Throughput medio por etiqueta"),
                                     ("pct", "canales_comparado.png", "Canales en uso (%)", "Canales en uso por etiqueta")):
        fig, ax = plt.subplots(figsize=(8, 4))
        for i, (s, c) in enumerate(zip(ss, SERIES)):
            v = per_label(s, key)
            mean = [v[g].mean() if g in v and len(v[g]) else np.nan for g in groups]
            sd = [v[g].std(ddof=1) if g in v and len(v[g]) > 1 else 0 for g in groups]
            x = np.arange(len(groups)) - .4 + w * (i + .5)
            if key == "rssi":
                ax.errorbar(x, mean, yerr=sd, fmt="o", c=c, capsize=3, label=s["name"])
            else:
                ax.bar(x, mean, w * .9, color=c, label=s["name"])
        ax.set_xticks(range(len(groups)), groups)
        ax.set(ylabel=ylabel, title=title)
        ax.legend(fontsize=7)
        figs.append((name, fig))

    fits = [(s["name"], pl) for s in ss if (pl := pathloss(s))]
    if fits:
        fig, ax = plt.subplots(figsize=(8, 4))
        _pathloss_plot(ax, fits, u)
        figs.append(("perdida_trayecto_comparada.png", fig))

    head = ["Medición", "Muestras", f"RSSI medio\n({u})", "Desvío\n(dB)", "Throughput\n(kbit/s)", "Canales\nen uso",
            "n"]
    body = []
    for s in ss:
        pl = pathloss(s)
        f = lambda v, d=1: f"{np.nanmean(v):.{d}f}" if (~np.isnan(v)).any() else "--"
        body.append([s["name"], str(len(s["rows"])), f(s["rssi"]), f"{np.nanstd(s['rssi'], ddof=1):.1f}" if (~np.isnan(s["rssi"])).sum() > 1 else "--",
                     f(s["thr"]), f(s["pct"], 0) + " %", f"{pl[0]:.2f}" if pl else "--"])
    lines = [f"{len(ss)} mediciones comparadas. Las gráficas agrupan las muestras por etiqueta;",
             "conviene usar las mismas etiquetas (por ejemplo \"1 m\", \"2 m\") en cada medición.",
             "Los canales se comparan en porcentaje porque LE usa 37 canales de datos y clásico 79."]
    if len(set(s["unit"] for s in ss)) > 1:
        lines.append("Ojo: el RSSI de LE está en dBm y el de clásico es relativo (dB rel.); no se comparan entre sí.")
    lines += ["", "Resumen:"]
    out = os.path.join(out_root, "comparacion_" + time.strftime("%Y%m%d-%H%M%S"))
    return out, _save(figs, out, "comparacion.pdf", "Comparación de mediciones Bluetooth", lines, [(head, body)])
