import * as React from "react";

/**
 * ARIA wiring inherited from an enclosing `Field`, so a control nested inside a
 * wrapper element still gets the field's hint/error text. Kept free of other
 * imports so `@/components/ui/*` can use it without an import cycle.
 */
export type FieldAria = {
  describedBy?: string;
  invalid?: boolean;
};

export const FieldContext = React.createContext<FieldAria>({});

/** ARIA props for a control inside a `Field`; spread before explicit props so the caller wins. */
export function useFieldAria(): { "aria-describedby"?: string; "aria-invalid"?: true } {
  const { describedBy, invalid } = React.useContext(FieldContext);
  return React.useMemo(
    () => ({
      ...(describedBy ? { "aria-describedby": describedBy } : {}),
      ...(invalid ? { "aria-invalid": true as const } : {}),
    }),
    [describedBy, invalid],
  );
}

/** Merge two `aria-describedby` values into one space-separated, de-duplicated id list. */
export function joinDescribedBy(
  explicit: string | undefined,
  inherited: string | undefined,
): string | undefined {
  const ids = new Set<string>();
  for (const value of [explicit, inherited]) {
    for (const id of (value ?? "").split(/\s+/)) if (id) ids.add(id);
  }
  return ids.size ? [...ids].join(" ") : undefined;
}
