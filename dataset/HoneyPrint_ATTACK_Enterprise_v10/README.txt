HoneyPrint ATT&CK Enterprise Dataset v10

TRAIN IN GOOGLE COLAB (optional: HoneyPrint_ATTACK_Model_v10.zip is already trained and installed)
1. Open HoneyPrint_ATTACK_Training_v10.ipynb in Google Colab.
2. Click Runtime > Run all. No GPU needed; about 3 minutes on a CPU, with progress.
3. When the file picker opens, select both files:
     honeyprint_attack_v10.csv
     attack_taxonomy.csv
4. The last cell downloads HoneyPrint_ATTACK_Model_v10.zip. Install it with:
     ./.venv/bin/python research/install_model.py HoneyPrint_ATTACK_Model_v10.zip

WHAT CHANGED SINCE v9
- Fresh real interactions from the live honeypot (OctoPrint and Klipper): web UI
  clicks and page changes, OctoPrint terminal / API G-code, print job events,
  uploads. At most 40 rows per kind of interaction, training only.
- New labels in the reference: T1595.001 Scanning IP Blocks, T1595.002
  Vulnerability Scanning (scans are classified by the dashboard rules).
- Same labels and features as v9 (feature schema v4, MITRE ATT&CK v20.1,
  no "Benign" class).

RESULTS (held-out runs, never seen in training)
  Events passing the confidence gate (0.81): 88.3%, accuracy there 99.9% (v9: 98.1%)
  Routine use correct: 99.0%   Attacks correct: 97.1%
  Routine use raised to a more severe technique: 0.08%
  On real events the model never saw, it agreed with the rules on every
  event above the gate.
