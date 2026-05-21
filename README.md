# Custos - Enterprise AI Surveillance & Anomaly Detection

Custos is a state-of-the-art, enterprise-grade AI-powered surveillance platform that transforms legacy video streams into active, intelligent risk-assessment monitors. Powered by YOLOv8 object detection, advanced temporal tracking, and a robust math-driven behavioral threat engine, Custos autonomously detects restricted area intrusions, suspicious behavior anomalies (crouching, erratic pacing, freezing, lingering), camera tampering, and dispatches real-time security alerts.

---

## 🖥️ Modern Premium Dark Dashboard
Custos features a premium, responsive dark-themed monitoring console designed for operations centers:
*   **Live Stream Feed:** Real-time visual monitoring overlaying active YOLO detection vectors.
*   **HTML5 Interactive Canvas Layer:** Draw and classify safety boundaries (HIGH and WATCH zones) with low-latency responsiveness.
*   **Progressive Threat Telemetry:** Live risk-score progress bars and telemetry updates streamed over high-speed WebSocket connections.
*   **Security Audit Logs & Evidence Viewer:** Interactive tables of historic security alerts complete with JPEG snapshots and MP4 evidence recordings.
*   **Role-Based Access Control (RBAC):** Restrict configuration settings, zone changes, and alert resolutions to Admins and Operators, leaving a read-only stream for Viewers.

---

## 🔄 Stage 2 Stabilization & Optimization Updates

In Stage 2, Custos has been upgraded with critical stabilization fixes designed to eliminate false positives, prevent thread crashes, and optimize alert tracking for high-traffic environments. 

### 1. Alert Manager & Cooldown Filtration (Preventing Alert Spam)
*   **The Problem in Stage 1:** The alert check was executed on every single frame. Although the database and Telegram integrations successfully enforced a 60-second cooldown, the frontend in-memory history log (`self.alert_history`) was updated on every frame where the risk score remained high. This resulted in the dashboard sidebar being flooded with dozens of duplicate alerts every second when a subject lingered in front of a camera.
*   **The Stabilized Solution:** Refactored `check_and_send()` to return a boolean indicating whether an alert was actually dispatched. The camera worker thread was modified to only append to `self.alert_history` when `check_and_send()` returns `True`.
*   **Result:** A clean, actionable dashboard sidebar listing alerts with a strict, consistent 60-second cooldown between entries.

### 2. Tracker Session Protection (Preventing Jitter/Fake Visits)
*   **The Problem in Stage 1:** The tracker reset the still-detection state machine and the visit flag (`visit_counted = False`) as soon as the bounding box movement crossed a basic pixel delta (e.g., due to slight YOLO bounding box shifts, subject breathing, or hand movement). This triggered dozens of fake visits ("circling" flags) for a single person standing or sitting in one place.
*   **The Stabilized Solution:** Refactored the visit state logic inside `update_zone_state()`. Once a visit session is counted inside a zone, the `visit_counted` flag remains locked to `True`. The visit status is only cleared when the person completely exits the zone (`in_zone = False`).
*   **Result:** The system counts exactly one visit session for a lingering target, completely eliminating false repeated "circling" alerts.

### 3. Guard Mode Score Capping (Preventing False 100/94+ Spikes)
*   **The Problem in Stage 1:** Solo, uncorroborated, and inherently unreliable behaviors (such as lingering) were capped inside the update loop. However, because the Guard Mode 2.0x multiplier and the 2-frame smoothing were applied afterward, threat scores easily overshot the caps, pegging at 100 or peaking at 94+.
*   **The Stabilized Solution:** Classified risk signals into reliable indicators (crouching, running, pacing) vs. unreliable indicators (lingering). Implemented a strict post-multiplier cap directly on `raw_score` when only unreliable behaviors are present:
    *   **Single Unreliable Threat (e.g., Lingering):** Hard-capped at `80` in Guard Mode (warrants an alert at night, but prevents pegging at 100) and `55` in Day Mode (no alert).
    *   **Corroborated Unreliable Threats:** Hard-capped at `95` in Guard Mode and `85` in Day Mode.
*   **Result:** The threat meter gracefully plateaus instead of instantly climbing to 100 on uncorroborated signals.

### 4. Code Crash Prevention & Global Import Audit
*   **The Problem in Stage 1:** Missing package imports (specifically `NameError: name 'os' is not defined` inside `camera_manager.py`) caused background threads to silently crash and disconnect camera feeds whenever a security alert was triggered.
*   **The Stabilized Solution:** Performed a comprehensive audit of the codebase, corrected all global imports, and validated the thread initialization modules. Dry-run checks confirm that all imports and threads run stably under load.
*   **Result:** Absolute execution stability and zero runtime thread failures.

---

## 🗺️ Robust Perimeter Zone Collision Math
To eliminate false alarms while maintaining absolute perimeter integrity, Custos implements a three-tier robust collision checking pipeline in `PersonTracker.is_person_in_zone()`:

```
                  +-----------------------------------+
                  |            WATCH ZONE             |
                  |                                   |
                  |    [1] Foot Point (with Buffer)   |
                  |                o                  |
                  |               / \                 |
                  |              /   \                |
                  |             | [2] | <--- Center   |
                  |              \   /       Point    |
                  |               \ /                 |
                  |              [===] <--- Foot      |
                  |                                   |
                  |    [3] Overlap: Area(I) / Area(B) |
                  +-----------------------------------+
```

### 1. Foot-Point Detection with Safety Buffer
Standard center-point checks trigger alerts too early (e.g., when a person walks past a zone but their chest overlaps). Custos tracks the **foot-point** (the bottom-center of the bounding box) which represents physical ground contact. 
We apply a bidirectional **tolerance buffer** ($T = 10\text{px}$) expanding the zone boundaries:
$$\text{Inside} \iff (x_1 - T \le x_{\text{foot}} \le x_2 + T) \land (y_1 - T \le y_{\text{foot}} \le y_2 + T)$$
This buffer ensures high perimeter sensitivity and guarantees that close boundary touches are caught.

### 2. Bounding Box Center-Point Check
If the bounding box center $(c_x, c_y)$ is inside the boundary, the target is flagged as occupied. This serves as a vital safeguard for high-angle views or partial camera feeds.

### 3. Area Intersection Ratio Overlap (Intersection over Area)
When a target is partially obscured (e.g., behind a partition, counter, or camera edge) so that their foot is off-screen, Custos calculates the geometric overlap area $I$ between the bounding box $B$ and the zone $Z$:
$$I = \max(0, \min(B_{x2}, Z_{x2}) - \max(B_{x1}, Z_{x1})) \times \max(0, \min(B_{y2}, Z_{y2}) - \max(B_{y1}, Z_{y1}))$$
A collision is confirmed if the intersection represents a significant fraction of either the target or the zone:
$$\left( \frac{\text{Area}(I)}{\text{Area}(B)} > 0.15 \right) \lor \left( \frac{\text{Area}(I)}{\text{Area}(Z)} > 0.30 \right)$$

---

## 📈 Progressive Threat Scoring & Integrator Engine
To prevent the common surveillance flaw where the risk score instantly spikes to $100\%$ on minor noise (Integrator Overflow), Custos distinguishes between **Immediate Threats** and **Behavior Rates**:

### 1. Mathematical Scoring Formula
At each time step (elapsed time $\Delta t$), the persistent score $S$ is computed using the following equation:
$$S_{t} = \max\left(0.0, \min\left(100.0, S_{t - \Delta t} - (\text{Decay} \times \Delta t) + (\delta_{\text{behavior}} \times \Delta t) + \delta_{\text{instant}}\right)\right)$$

*   $\delta_{\text{instant}}$: Instantly added when entering restricted high-security zones ($+60$ in Day mode, $+100$ in Guard mode) or when camera tampering is triggered ($+100$).
*   $\delta_{\text{behavior}}$: Sum of weighted behavioral threat rates per second. Because it is scaled by $\Delta t$, the score rises gradually, requiring persistent suspicious activity to breach the alert threshold ($60.0$).

### 2. Behavioral Signals & Time-Scaled Progressive Rates
| Behavior Signal | Weight ($\delta_{\text{behavior}}$) | Min Duration to Flag | Time to Reach Threshold ($60.0$) solo | Description |
| :--- | :---: | :---: | :---: | :--- |
| **Running** | $28$ pts/s | Immediate | $2.14$ seconds | Rapid motion across frames. |
| **Crouching** | $35$ pts/s | $3.0$ seconds | $1.71$ seconds | Height shrink ratio $< 65\%$. |
| **Erratic** | $22$ pts/s | $8$ frames | $2.72$ seconds | Standard deviation of speed $> 12$. |
| **Pacing** | $20$ pts/s | $10$ frames | $3.00$ seconds | Continuous direction reversals. |
| **Lingering** | $18$ pts/s | $60.0$ seconds | $3.33$ seconds | Dwell time exceeds loitering limits. |
| **Frozen** | $14$ pts/s | $3.0$ seconds | $4.28$ seconds | Sudden stop after fast movement. |
| **Circling** | $18$ pts/s | $2$ visits | $3.33$ seconds | Rapid repeat visits to the zone. |

### 3. Active-Threat Decay Suspension (Anti-Masking)
The base threat score decays naturally when no malicious activity is detected. The decay rate adjusts based on target presence:
*   **No one in view:** $\text{Decay} = 8 \times 7.0 = 56.0\text{ pts/s}$ (fast drop).
*   **Target in observation zone (no threat):** $\text{Decay} = 8 \times 3.5 = 28.0\text{ pts/s}$.
*   **Target in restricted zone:** $\text{Decay} = 8 \times 0.4 = 3.2\text{ pts/s}$.

**Critical Feature:** If any behavioral signal is active ($\delta_{\text{behavior}} > 0$ or $\delta_{\text{instant}} > 0$), the decay rate is set to **$0.0$**.
This prevents decay masking, allowing lower-weight behaviors (like pacing at $20\text{ pts/s}$) to successfully accumulate and trigger alerts, instead of being instantly cancelled out by the zone decay rate of $28.0\text{ pts/s}$.

### 4. Dwell Time Re-Entry Gap Tolerance
To accurately reflect behavior sessions, the system tracks target dwell times. When a person steps outside a zone boundary:
*   **Quick Return ($< 30$ seconds):** Dwell time accumulates seamlessly across the brief gap.
*   **Prolonged Exit ($\ge 30$ seconds):** Dwell time (`zone_total_time`) resets to `0.0`, treating their return as a brand-new independent visit.

---

## 🛠️ Setup and Installation (Windows)

1.  **Verify Prerequisites:** Ensure Python 3.8 - 3.11 is installed. (Avoid Python 3.12+ as OpenCV/PyTorch binary dependencies may conflict).
2.  **Run Installer:** Double-click the `setup.bat` file.
    *   Creates a local virtual environment (`venv/`).
    *   Upgrades pip and installs all required dependencies from `requirements.txt`.
    *   Spawns the Flask+Socket.IO server and opens the dashboard at `http://localhost:5000`.

*Or install manually via terminal:*
```cmd
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python run_server.py
```

---

## 🚀 Running on Startup (Windows Task Scheduler)
To configure Custos as a headless persistent system that starts automatically on boot:
1.  Press `Win + R`, type `taskschd.msc`, and hit Enter.
2.  Select **Create Task** on the right side.
3.  **General Tab:**
    *   Name: `Custos AI Surveillance`
    *   Select **"Run whether user is logged on or not"**
    *   Check **"Run with highest privileges"**
4.  **Triggers Tab:**
    *   Click **New...** -> Begin task: **"At startup"**
5.  **Actions Tab:**
    *   Click **New...** -> Action: **"Start a program"**
    *   Program/script: `cmd.exe`
    *   Arguments: `/c "C:\Path\To\custos-stage2\setup.bat"` (Update to match your actual directory)
6.  **Conditions Tab:**
    *   Uncheck "Stop if the computer switches to battery power".
7.  Click **OK** and enter your credentials. The server will now run persistently in the background.
