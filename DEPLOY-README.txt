SMSGate operator assignment update
==================================

Files:
- app.py
- static/index.html

This update adds administrative operator/carrier assignment records, status tracking,
and audit history. It does not send telecom operator service commands or retrieve
network location. Existing SMS send/receive and webhook code is retained.

Deploy only after taking a fresh backup on the VPS:
  cd /opt/smsgate-consent-dashboard
  cp app.py app.py.pre-operator
  cp static/index.html static/index.html.pre-operator

Upload the two files to their matching paths, then:
  source .venv/bin/activate
  python -m py_compile app.py
  python -m pytest -q
  sudo systemctl restart smsgate-consent-dashboard
  sudo systemctl status smsgate-consent-dashboard --no-pager

New endpoints:
- GET    /api/operator-assignments
- POST   /api/operator-assignments
- PATCH  /api/operator-assignments/{assignment_id}
- GET    /api/operator-assignments/{assignment_id}/audit

Assignments require an existing contact with active consent and a carrier from
operator_directory.csv. Statuses: Pending, Assigned, In Progress, Completed, Rejected.
The app initializes the new SQLite tables automatically at startup; existing data
is not dropped or rewritten.
