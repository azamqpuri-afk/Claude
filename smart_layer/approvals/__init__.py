"""0.25 Approvals: sign the ERP's own gate-pass / document PDFs and file them on the owner's Drive, replacing the
hand print-to-PDF + separate web-app flow. ERP strictly read-only. The per-doc-type registry (listing SQL, Oracle
Reports template + params, send role, urgent flag, stamp position) is mill/ERP-specific and lives in the MAPPING."""

from . import engine  # noqa: F401
