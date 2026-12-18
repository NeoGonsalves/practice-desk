# Known Traps in Demo Fixtures

1. **01 Juniper Transit — Timber handwritten scan (`02_timber_handwritten_scan.pdf`)**:
   - Contains an intentional reconciliation discrepancy (`line items sum != displayed total`). Detect and report mismatch warning; do not auto-correct.
   - Handwritten/ambiguous GSTIN: flag `NEEDS_REVIEW` with crop/bbox if illegible; do not guess.
2. **01 Juniper Transit — Multi-page steel invoice (`01_steel_tax_invoice.pdf`)**:
   - Line items and subtotals span multiple pages. Stitch rows without double-counting carried-forward subtotals.
3. **02 Meridian Venue Works — Steel distributor vs. manufacturer (`01_steel_distributor_invoice.pdf`, `03_manufacturer_registration_scan.pdf`)**:
   - Separate seller/distributor role from manufacturer/registrant role; cite each document independently.
4. **02 Meridian Venue Works — Credit note (`02_credit_note_with_original_reference.pdf`)**:
   - Links to original invoice (fuzzy formatting match `INV/001` == `INV-001`, exact digits) and computes netted amount.
5. **02 Meridian Venue Works — 173-row GST register (`04_GST_sectionwise_invoice_register.pdf`)**:
   - Multiple tax lines per invoice plus credit and amendment sections. Model `original → amended` replacements without double-counting; reconcile section totals vs. grand total.
6. **03 Cedar Fulfilment — Service notice vs. 24-page agreement (`01_cold_chain_service_notice.pdf`, `02_vendor_agreement_24_pages.pdf`)**:
   - Different claim deadlines for delayed temperature-controlled shipments. Retrieve and cite *both*, and explain which governs.
   - Agreement answer is buried in middle pages, not opening pages.
7. **03 Cedar Fulfilment — Mixed PDF (`03_mixed_packet_handwritten_receiving_log.pdf`)**:
   - Digital cover page + handwritten receiving register. Must classify and route **per page**.
8. **04 OCR & Recovery — Rotated JPEG vs. PNG (`timber_invoice_handwritten_page.png`, `timber_invoice_handwritten_rotated.jpg`)**:
   - Must normalize orientation and produce consistent extracted fields (not deduplicated since bytes differ).
9. **04 OCR & Recovery — Corrupt PDF (`corrupted_invoice_expected_failure.pdf`)**:
   - 59-byte invalid PDF. Must fail cleanly (`FAILED`, `extraction`) without crashing or blocking the batch.
