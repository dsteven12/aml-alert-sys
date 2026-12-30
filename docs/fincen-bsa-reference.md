# FinCEN and BSA Compliance Reference

This reference lists current Bank Secrecy Act (BSA) and Financial Crimes Enforcement Network (FinCEN) rules through 2026. Check this document before you recommend or approve any change to the Anti-Money Laundering (AML) monitoring engine.

> [!NOTE]
> Use this file as a design guardrail during Proof of Concept (POC) changes. It does not replace formal legal or compliance sign-off in production.

## 1. 2024–2026 FinCEN and BSA Modernization Updates

- **April 2026 AML/CFT Program Modernization NPRM:** FinCEN replaced the mid-2024 Notice of Proposed Rulemaking (NPRM) with a superseding April 2026 proposal.
  - The rule separates program *establishment* (required baseline pillars) from program *maintenance* (ongoing operations).
  - It prioritizes risk-based effectiveness ("quality over quantity") to reduce defensive, low-value Suspicious Activity Reports (SARs).
  - It adds national AML/CFT priorities directly into risk assessments and program operations.
  - It requires federal banking regulators to consult FinCEN before major AML program enforcement actions.
- **Investment Advisers (IA) AML Rule (Extended to 2028):** FinCEN finalized the IA AML rule in August 2024. A December 2025 final rule moved the effective date to **January 1, 2028** to align with Customer Identification Program (CIP) rules.
- **Model Risk Management and Exam Expectations:** Interagency model risk guidance **SR 26-2** (superseding SR 11-7) and the **FFIEC BSA/AML Examination Manual** require:
  - Conceptual soundness aligned to known money laundering typologies.
  - Verified data integrity and lineage from source feeds into the monitoring engine.
  - Outcome analysis (backtesting) to track alert volume and false-positive rates.
  - Empirically justified threshold tuning with written audit trails.
  - **Shadow mode (parallel testing)** before live deployment of new or tuned rules.

## 2. Non-Negotiable Statutory and Exam Guardrails

- **CTR ($10,000) and Structuring (31 U.S.C. § 5324):** Cash transactions above `$10,000` in one business day need a Currency Transaction Report (CTR). Keep exact `$10,000` cash CTR events separate from structuring alerts while monitoring repeated cash activity near the threshold.
- **30-Day SAR Filing Clock (60 Days Without a Suspect):** The SAR clock starts on the date of initial detection of suspicious facts. Protect earliest-opened case ordering so analysts do not miss filing deadlines. Never silently reopen or overwrite `CLOSED` cases without an immutable audit record.
- **Auditability and Data Lineage:** Keep immutable evidence snapshots on every alert (`ruleset_hash`, full pass/fail condition results, and contributing transaction IDs). Quarantine malformed rows with the raw payload and error reason instead of dropping data silently.
- **No Arbitrary Tuning:** Never propose threshold changes without empirical volume and impact proof from backtesting or shadow mode. Record why each change was made.

## 3. Feature-Specific Compliance Guardrails

### Shadow Mode and New-Rule Approval Gate

- **Isolate Live Queues:** Shadow runs must never open live analyst cases or start SAR filing clocks.
- **Require Proof Before Activation:** Block activation of newly created rules until a completed shadow run records hit counts, affected customers, and scanned volume.
- **Preserve Baseline Stability:** Keep existing baseline rules operational and track rule hashes cleanly across restarts.
- **Prevent Rubber-Stamp Reviews:** Record scanned transaction counts clearly so examiners can tell if a rule ran against real data.

### Rapid Passthrough (Rapid Movement of Funds / Funnel Accounts)

- **Short Rolling Window:** Measure outbound-to-inbound pass-through over a short rolling UTC window (for example, `48` hours).
- **Minimum Inflow Floor:** Require a meaningful inflow floor (for example, `$10,000`) to avoid false-positive noise on small retail accounts.
- **Zero-Denominator Guard:** Return `0.0` safely when total inbound volume in the window equals zero. Never raise an unhandled math error or drop the transaction.
- **Full Evidence Proof:** Record inbound total, outbound total, computed pass-through ratio, and contributing transaction IDs in `evidence_json`.

## 4. Pre-Recommendation Compliance Checklist

Check these five items before you propose any option during a live change:

1. **CTR Separation:** Does the change keep exact `$10,000` cash CTR handling distinct from structuring detection?
2. **SAR Clock Safety:** Does the change protect earliest-opened ordering and keep `CLOSED` cases immutable?
3. **Empirical Proof:** Does every new rule or threshold change provide measurable volume impact before live alerts fire?
4. **Data Lineage:** Do malformed rows go to quarantine and do triggered alerts keep full condition-level proof?
5. **Risk-Based Focus:** Does the recommended option reduce low-value noise while covering high-risk money laundering patterns?
