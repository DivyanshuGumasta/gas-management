AGNI GAS AGENCY — STOCK HISTORY FILTER OVERRIDE

WHAT THIS ADDS
- A single Filter dialog inside Stock history.
- Cylinder sizes support multiple selections, Select all, and clearing the selection.
- With no sizes selected, all cylinder sizes and ordinary stock items are shown.
- From and To dates are independently optional and inclusive.
- Supplier filtering covers purchases, ordinary-item purchases, supplier-specific cylinder adjustments,
  supplier-linked damage/returns, and damaged-cylinder dispatches.
- Load More keeps the active filters and starts again at the first page whenever filters are applied.
- A small nullable supplier_id database migration is applied automatically by the existing db.py startup migration.

EXPORTS
No export code or export behaviour is changed. The override does not include customers_common.js,
stock_extra.js, api/exports.py, or any export-specific files.

INSTALL
1. Make a copy of your Agni Gas project folder (recommended before any code change).
2. Extract this ZIP into the project root — the folder containing api/, static/, templates/, and db.py.
3. Run:
       python APPLY_STOCK_HISTORY_FILTERS.py
   Or pass the project root as an argument:
       python APPLY_STOCK_HISTORY_FILTERS.py "C:\\path\\to\\gas-management"
4. The script checks all expected source sections before changing anything. If a source section does not
   match, it stops without changing project files.
5. Each changed file gets a sibling backup ending in:
       .pre-stock-history-filter.bak
6. Restart the application. On startup, db.py adds the new nullable supplier_id column to older databases.

TEST CHECKLIST
- Open Stock & Price > Stock history.
- Open Filter: confirm the old size chips are gone and the three filters are inside the dialog.
- Apply with every size unchecked and no other filters: confirm the full history appears.
- Select one cylinder size, then several sizes: confirm only the selected cylinder sizes appear.
- Select all sizes: confirm all sizes and ordinary stock-item movements appear.
- Select only From, only To, and then both dates: confirm the range is inclusive.
- Try From later than To: confirm the dialog shows a validation error and does not apply.
- Select a supplier: confirm purchase movements and other supplier-linked stock changes appear.
- Combine size + dates + supplier.
- Use Show older: confirm it retains the active filter combination.
- Clear filters: confirm the full history returns.
- Test both Normal and Internal modes if both are used.

NOTES
- Old purchase history already has supplier attribution through purchases.supplier_id.
- Old damaged-cylinder dispatches can be attributed through damaged_cylinder_dispatch_items.
- Supplier-specific adjustments, newly marked damage, and good-cylinder returns are attributed from this
  version onward. Earlier records of those movement types may not have an unambiguous supplier link.
- This override is a local testing patch, not a commit or change to GitHub.
