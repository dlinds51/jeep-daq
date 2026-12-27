#!/usr/bin/env python3
"""Plot a PiData DAQ recording to PNG without needing a graphical desktop.

Examples:
    python plot_daq.py daq_data/record_20261225_123456_000000Z.csv
    python plot_daq.py recording.csv --stacked
    python plot_daq.py recording.csv --channels 1 4 --start 5 --end 15
    python plot_daq.py recording.csv --raw -o raw.png
"""
import argparse
import csv
import json
import math
import re
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator

COLORS = {1: "#1775c9", 2: "#138a61", 3: "#b57613", 4: "#8055ba"}


def as_number(value):
    """Convert missing/non-finite voltage samples to gaps in the plot."""
    try:
        v = float(value)
        return v if math.isfinite(v) else math.nan
    except (TypeError, ValueError):
        return math.nan


def read_recording(path, channels, raw=False):
    # The DAQ saves exact user-assigned names and calibration in a JSON sidecar.
    settings = {}
    sidecar = Path(str(path) + ".json")
    if sidecar.is_file():
        try:
            settings = json.loads(sidecar.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            print("Warning: could not read the settings sidecar; using CSV headers.")
    times, events, values, names = [], [], {}, {}
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        if "elapsed_s" not in header:
            raise ValueError("The CSV must contain an elapsed_s column (PiData format).")
        time_col = header.index("elapsed_s")
        event_col = header.index("trigger") if "trigger" in header else None
        indexes = {}
        for channel in channels:
            raw_header = f"ch{channel}_raw_v"
            matches = [(i, h) for i, h in enumerate(header)
                       if re.fullmatch(fr"ch{channel}_.+_v", h)]
            if raw:
                col = next(((i, h) for i, h in matches if h == raw_header), None)
            else:
                # Dashboard writes raw first, then calibrated. Choosing the last
                # match also handles channel names that happen to be 'raw'.
                col = matches[-1] if matches else None
            if col is None:
                raise ValueError(f"No {'raw' if raw else 'calibrated'} voltage column for CH{channel}.")
            index, heading = col
            text = re.sub(fr"^ch{channel}_|_v$", "", heading).replace("_", " ")
            title = f"CH{channel}" if raw or text.upper() == f"CH{channel}" else f"CH{channel} · {text}"
            if not raw:
                metadata = settings.get("configuration", {}).get("channels", [])
                if len(metadata) >= channel:
                    label = str(metadata[channel-1].get("name", "")).strip()
                    if label and label.upper() != f"CH{channel}":
                        title = f"CH{channel} · {label}"
            indexes[channel] = index
            names[channel], values[channel] = title, []
        needed = max([time_col, *indexes.values(), event_col if event_col is not None else 0])
        for row in reader:
            if len(row) <= needed:
                continue
            t = as_number(row[time_col])
            if not math.isfinite(t):
                continue
            times.append(t)
            if event_col is not None and as_number(row[event_col]) == 1:
                events.append(t)
            for channel, index in indexes.items():
                values[channel].append(as_number(row[index]))
    if not times:
        raise ValueError("The CSV contains no valid samples.")
    if any(b < a for a, b in zip(times, times[1:])):
        raise ValueError("Elapsed timestamps are out of order; check the CSV.")
    origin = times[0]
    return [t-origin for t in times], values, names, [t-origin for t in events]


def make_plot(args):
    times, values, names, events = read_recording(args.csv, args.channels, args.raw)
    # Apply optional time window before plotting; missing values stay as NaN.
    if args.start is not None or args.end is not None:
        start = args.start if args.start is not None else times[0]
        end = args.end if args.end is not None else times[-1]
        if start > end:
            raise ValueError("--start must be less than or equal to --end.")
        keep = [i for i, t in enumerate(times) if start <= t <= end]
        if not keep:
            raise ValueError("No samples in the selected time range.")
        times = [times[i] for i in keep]
        values = {ch: [data[i] for i in keep] for ch, data in values.items()}
        events = [t for t in events if times[0] <= t <= times[-1]]
    if not any(math.isfinite(v) for data in values.values() for v in data):
        raise ValueError("All selected voltage samples are missing.")
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False,
                         "axes.spines.right": False, "axes.labelcolor": "#34445a",
                         "axes.edgecolor": "#a4adb8", "xtick.color": "#536176",
                         "ytick.color": "#536176", "path.simplify": False})
    count = len(args.channels)
    fig, axes = plt.subplots(count if args.stacked else 1, 1,
                            figsize=(12, max(5, count*2.1) if args.stacked else 6.5),
                            sharex=True, squeeze=False, constrained_layout=True)
    fig.patch.set_facecolor("#ffffff")
    title = args.title or f"PiData voltage recording — {'raw VBUS' if args.raw else 'calibrated'}"
    if args.stacked and events:
        title += "\nRed dashed line = trigger"
    fig.suptitle(title, fontsize=14, fontweight="bold", color="#17263b")
    flat = axes.ravel()
    for i, channel in enumerate(args.channels):
        ax = flat[i if args.stacked else 0]
        ax.plot(times, values[channel], label=names[channel], color=COLORS[channel],
                linewidth=1.25, marker="." if len(times) == 1 else None)
        if args.stacked:
            valid = [v for v in values[channel] if math.isfinite(v)]
            details = f"Min {min(valid):.4f} V  |  Max {max(valid):.4f} V" if valid else "No valid samples"
            ax.set_title(f"{names[channel]}   ·   {details}", loc="left", fontsize=10,
                         color=COLORS[channel], pad=5)
    for ax in flat:
        ax.grid(True, color="#e0e5ec", linewidth=0.7)
        ax.set_axisbelow(True)
        ax.set_ylabel("Voltage (V)")
        ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
        for i, t in enumerate(events):
            ax.axvline(t, color="#cf4949", linestyle="--", linewidth=1.1,
                       label="Trigger" if i == 0 and not args.stacked else None)
        if len(times) > 1:
            ax.set_xlim(times[0], times[-1])
    flat[-1].set_xlabel("Time from recording start (s)")
    if not args.stacked:
        flat[0].legend(loc="best", frameon=True, ncol=min(count, 2))
    output = args.output or args.csv.with_suffix(".png")
    if output.suffix.lower() != ".png":
        raise ValueError("The output must have a .png extension.")
    if output.resolve() == args.csv.resolve():
        raise ValueError("Output cannot overwrite the input CSV.")
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=args.dpi, facecolor="white", format="png")
    plt.close(fig)
    print(f"Saved: {output.resolve()}")
    print(f"Plotted {len(times):,} scans, {len(args.channels)} channels, {times[-1]-times[0]:.3f} seconds.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("csv", type=Path, help="PiData CSV recording")
    p.add_argument("-o", "--output", type=Path, help="PNG path; defaults to the CSV filename with .png")
    p.add_argument("--stacked", action="store_true", help="Separate subplot for every selected channel")
    p.add_argument("--raw", action="store_true", help="Plot raw VBUS instead of calibrated voltage")
    p.add_argument("--channels", type=int, nargs="+", choices=range(1,5), default=[1,2,3,4])
    p.add_argument("--start", type=float, help="First time to plot in seconds from recording start")
    p.add_argument("--end", type=float, help="Last time to plot in seconds from recording start")
    p.add_argument("--title", help="Custom plot title")
    p.add_argument("--dpi", type=int, default=160, help="PNG resolution (default 160 DPI)")
    args = p.parse_args()
    args.channels = list(dict.fromkeys(args.channels))
    if args.dpi <= 0:
        p.error("--dpi must be positive")
    try:
        make_plot(args)
    except (ValueError, OSError) as exc:
        p.exit(1, f"Error: {exc}\n")

if __name__ == "__main__":
    main()
