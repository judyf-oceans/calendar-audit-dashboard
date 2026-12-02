import streamlit as st
import datetime
import pytz
import icalendar
import recurring_ical_events
import pandas as pd
import numpy as np
import plotly.express as px
import plotly.graph_objects as go

st.set_page_config(page_title="Calendar & Meeting Load Audit", layout="wide")

# --- SIDEBAR CONTROLS ---
st.sidebar.header("1. Upload Calendars (.ics)")
uploaded_files = st.sidebar.file_uploader(
    "Upload one or more exported .ics files",
    type=["ics","ical"],
    accept_multiple_files=True
)

st.sidebar.header("2. Analysis Parameters")
today = datetime.date.today()
default_year = today.year
default_month = today.month - 1 if today.month > 1 else 12
if today.month == 1:
    default_year -= 1

target_year = st.sidebar.number_input("Year", min_value=2020, max_value=2030, value=default_year)
target_month = st.sidebar.selectbox("Month", list(range(1, 13)), index=default_month - 1)
tz_name = st.sidebar.selectbox("Timezone", ["Asia/Colombo", "UTC", "America/New_York", "America/Los_Angeles", "Europe/London"], index=0)
b2b_threshold = st.sidebar.slider("Back-to-Back Buffer Threshold (mins)", min_value=0, max_value=30, value=15, step=5)

st.title("📊 Calendar & Meeting Load Executive Dashboard")
st.markdown("Audit meeting density, back-to-back gridlock, and protected Deep Work windows across personal or team calendars.")

if not uploaded_files:
    st.info("👈 Upload at least one `.ics` calendar file in the left sidebar to generate the dashboard.")
    st.stop()

# --- PARSING & FEATURE ENGINEERING ---
LOCAL_TZ = pytz.timezone(tz_name)
start_date = LOCAL_TZ.localize(datetime.datetime(int(target_year), int(target_month), 1, 0, 0, 0))
if target_month == 12:
    end_date = LOCAL_TZ.localize(datetime.datetime(int(target_year) + 1, 1, 1, 0, 0, 0))
else:
    end_date = LOCAL_TZ.localize(datetime.datetime(int(target_year), int(target_month) + 1, 1, 0, 0, 0))

@st.cache_data
def parse_calendars(files_data, start_dt, end_dt, timezone_str):
    tz = pytz.timezone(timezone_str)
    all_records = []

    for file_name, raw_bytes in files_data:
        cal_owner = file_name.replace(".ics", "")
        cal = icalendar.Calendar.from_ical(raw_bytes)
        events = recurring_ical_events.of(cal).between(start_dt, end_dt)

        for event in events:
            dtstart = event.get("DTSTART").dt
            dtend = event.get("DTEND").dt

            # Skip all-day events
            if not isinstance(dtstart, datetime.datetime) or not isinstance(dtend, datetime.datetime):
                continue

            dtstart = dtstart.astimezone(tz) if dtstart.tzinfo else tz.localize(dtstart)
            dtend = dtend.astimezone(tz) if dtend.tzinfo else tz.localize(dtend)
            duration_hrs = (dtend - dtstart).total_seconds() / 3600.0

            if duration_hrs <= 0 or duration_hrs > 12:
                continue

            attendees = event.get("ATTENDEE", [])
            if not isinstance(attendees, list):
                attendees = [attendees] if attendees else []

            my_status = "ACCEPTED"
            valid_attendees = []
            for att in attendees:
                att_str = str(att).lower()
                if "resource.calendar.google.com" in att_str:
                    continue
                valid_attendees.append(att_str)
                if cal_owner.lower() in att_str:
                    my_status = att.params.get("PARTSTAT", "ACCEPTED")

            if my_status == "DECLINED":
                continue

            organizer = str(event.get("ORGANIZER", "")).lower()
            is_solo = (len(valid_attendees) == 0) or (
                len(valid_attendees) == 1 and cal_owner.lower() in valid_attendees[0] and (not organizer or cal_owner.lower() in organizer)
            )
            event_type = "Deep Work" if is_solo else "Meeting"
            is_recurring = bool(event.get("RRULE") or event.get("RECURRENCE-ID"))

            headcount = max(len(valid_attendees), 1)
            if is_solo:
                size_bucket = "Solo (Deep Work)"
            elif headcount == 2:
                size_bucket = "1:1 (2 people)"
            elif 3 <= headcount <= 5:
                size_bucket = "Small Group (3-5)"
            else:
                size_bucket = "Large Sync (6+)"

            all_records.append({
                "calendar": cal_owner,
                "summary": str(event.get("SUMMARY", "No Title")),
                "start": dtstart,
                "end": dtend,
                "date": dtstart.date(),
                "day_of_week": dtstart.strftime("%A"),
                "hour": dtstart.hour,
                "duration_hrs": duration_hrs,
                "type": event_type,
                "cadence": "Recurring" if is_recurring else "One-off",
                "headcount": headcount,
                "size_bucket": size_bucket,
                "is_organizer": cal_owner.lower() in organizer or not organizer
            })

    return pd.DataFrame(all_records)

files_payload = [(f.name, f.getvalue()) for f in uploaded_files]
df_all = parse_calendars(files_payload, start_date, end_date, tz_name)

if df_all.empty:
    st.warning("No events found for the selected month and year. Check the Month/Year filter in the sidebar.")
    st.stop()

# Calendar Selector Filter
calendar_options = ["All Calendars (Team Rollup)"] + sorted(df_all["calendar"].unique().tolist())
selected_cal = st.selectbox("Select View (Individual or Team Rollup)", calendar_options)

if selected_cal != "All Calendars (Team Rollup)":
    df = df_all[df_all["calendar"] == selected_cal].copy()
else:
    df = df_all.copy()

# --- CALCULATE DYNAMIC METRICS ---
meetings = df[df["type"] == "Meeting"].sort_values(["calendar", "start"]).reset_index(drop=True)
deep_work = df[df["type"] == "Deep Work"].copy()

# Gap & Overlap calculations per calendar per day
meetings["next_start"] = meetings.groupby(["calendar", "date"])["start"].shift(-1)
meetings["gap_mins"] = (meetings["next_start"] - meetings["end"]).dt.total_seconds() / 60.0
meetings["is_b2b"] = meetings["gap_mins"].apply(lambda x: True if pd.notnull(x) and 0 <= x <= b2b_threshold else False)
meetings["is_overlap"] = meetings["gap_mins"].apply(lambda x: True if pd.notnull(x) and x < 0 else False)

total_mtg_hrs = meetings["duration_hrs"].sum()
total_dw_hrs = deep_work["duration_hrs"].sum()
b2b_rate = (meetings["is_b2b"].sum() / len(meetings) * 100) if len(meetings) > 0 else 0
overlap_count = meetings["is_overlap"].sum()

# Fragmentation (Longest uninterrupted free window 9 AM - 6 PM per person-workday)
workdays = pd.date_range(start_date.date(), end_date.date() - datetime.timedelta(days=1), freq="B")
longest_free_blocks = []

for cal_name in df["calendar"].unique():
    cal_mtgs = meetings[meetings["calendar"] == cal_name]
    for day in workdays:
        day_start = LOCAL_TZ.localize(datetime.datetime.combine(day, datetime.time(9, 0)))
        day_end = LOCAL_TZ.localize(datetime.datetime.combine(day, datetime.time(18, 0)))
        day_mtgs = cal_mtgs[cal_mtgs["date"] == day.date()].sort_values("start")

        cursor = day_start
        max_gap = 0
        for _, row in day_mtgs.iterrows():
            m_start = max(row["start"], day_start)
            m_end = min(row["end"], day_end)
            if m_start > cursor:
                max_gap = max(max_gap, (m_start - cursor).total_seconds() / 3600.0)
            cursor = max(cursor, m_end)
        if day_end > cursor:
            max_gap = max(max_gap, (day_end - cursor).total_seconds() / 3600.0)
        longest_free_blocks.append(max_gap)

avg_focus_window = np.mean(longest_free_blocks) if longest_free_blocks else 0

# --- ROW 1: HEADLINE KPI CARDS ---
k1, k2, k3, k4, k5 = st.columns(5)
k1.metric("Total Meeting Hours", f"{total_mtg_hrs:.1f} hrs", f"{len(meetings)} meetings")
k2.metric("Scheduled Deep Work", f"{total_dw_hrs:.1f} hrs", f"{len(deep_work)} blocks")
k3.metric(f"Back-to-Back Rate (≤{b2b_threshold}m)", f"{b2b_rate:.1f}%", f"{meetings['is_b2b'].sum()} transitions", delta_color="inverse")
k4.metric("Avg Longest Free Window", f"{avg_focus_window:.1f} hrs/day", "9 AM – 6 PM window")
k5.metric("Double-Booked Overlaps", f"{overlap_count}", "Overlapping meetings", delta_color="inverse")

st.divider()

# --- ROW 2: INTERACTIVE CHARTS ---
c1, c2 = st.columns(2)
day_order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

with c1:
    st.subheader("Meeting Load by Day of Week")
    dow_df = meetings.groupby(["day_of_week", "cadence"], as_index=False)["duration_hrs"].sum()
    fig_dow = px.bar(
        dow_df, x="day_of_week", y="duration_hrs", color="cadence",
        category_orders={"day_of_week": day_order},
        labels={"day_of_week": "Day", "duration_hrs": "Hours", "cadence": "Type"},
        color_discrete_map={"Recurring": "#1f77b4", "One-off": "#7fb3d5"}
    )
    st.plotly_chart(fig_dow, use_container_width=True)

with c2:
    st.subheader("Meeting Hours by Group Size")
    size_order = ["1:1 (2 people)", "Small Group (3-5)", "Large Sync (6+)"]
    size_df = meetings.groupby("size_bucket", as_index=False)["duration_hrs"].sum()
    fig_size = px.pie(
        size_df, names="size_bucket", values="duration_hrs", hole=0.45,
        category_orders={"size_bucket": size_order},
        color_discrete_sequence=px.colors.qualitative.Safe
    )
    st.plotly_chart(fig_size, use_container_width=True)

# --- ROW 3: GRIDLOCK HEATMAP & WEEKLY BALANCE ---
c3, c4 = st.columns(2)

with c3:
    st.subheader("Calendar Gridlock Heatmap (Day × Hour)")
    heat_df = meetings[meetings["day_of_week"].isin(day_order)].groupby(["day_of_week", "hour"], as_index=False)["duration_hrs"].sum()
    heat_pivot = heat_df.pivot(index="hour", columns="day_of_week", values="duration_hrs").reindex(index=range(8, 20), columns=day_order).fillna(0)
    fig_heat = px.imshow(
        heat_pivot,
        labels=dict(x="Day of Week", y="Hour of Day (24h)", color="Meeting Hrs"),
        color_continuous_scale="Blues",
        aspect="auto"
    )
    st.plotly_chart(fig_heat, use_container_width=True)

with c4:
    st.subheader("Weekly Balance: Meetings vs. Deep Work")
    df["week"] = "Week " + df["start"].dt.isocalendar().week.astype(str)
    wk_df = df.groupby(["week", "type"], as_index=False)["duration_hrs"].sum()
    fig_wk = px.bar(
        wk_df, x="week", y="duration_hrs", color="type", barmode="group",
        labels={"week": "ISO Week", "duration_hrs": "Hours", "type": "Category"},
        color_discrete_map={"Meeting": "#e74c3c", "Deep Work": "#2ecc71"}
    )
    st.plotly_chart(fig_wk, use_container_width=True)

st.divider()

# --- ROW 4: ACTIONABLE OFFENDERS TABLE ---
st.subheader("🔍 Top Recurring Meeting Offenders")
rec_meetings = meetings[meetings["cadence"] == "Recurring"]
if not rec_meetings.empty:
    offenders = (
        rec_meetings.groupby("summary", as_index=False)
        .agg(
            occurrences=("duration_hrs", "count"),
            total_hours=("duration_hrs", "sum"),
            avg_attendees=("headcount", "mean"),
            calendars_impacted=("calendar", "nunique")
        )
        .sort_values("total_hours", ascending=False)
    )
    offenders["total_hours"] = offenders["total_hours"].round(1)
    offenders["avg_attendees"] = offenders["avg_attendees"].round(1)
    st.dataframe(offenders, use_container_width=True, hide_index=True)
else:
    st.write("No recurring meetings found in this period.")
