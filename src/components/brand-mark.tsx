import type { CSSProperties } from "react";
import { cn } from "@/lib/utils";

/** App mark: a PR branch whose merge node carries an approval check. Draws itself in on mount. */
export function BrandMark({ className }: { className?: string }) {
  const delay = (ms: number) => ({ "--d": ms }) as CSSProperties;
  return (
    <div
      aria-hidden="true"
      className={cn(
        "brand-mark relative flex size-8 shrink-0 items-center justify-center overflow-hidden rounded-[10px] bg-gradient-to-br from-[#0f172a] via-[#1e3a8a] to-[#1e1b4b] text-white shadow-[0_6px_16px_-6px_rgb(15_23_42/0.75),inset_0_1px_0_rgb(255_255_255/0.12)]",
        className,
      )}
    >
      <span className="pointer-events-none absolute inset-x-0 top-0 h-1/2 bg-gradient-to-t from-white/12 to-transparent" />
      <svg viewBox="88 80 336 338" className="relative size-[18px]" fill="none">
        <g stroke="currentColor" strokeWidth="30" strokeLinecap="round" strokeLinejoin="round">
          <path className="brand-draw" pathLength={1} style={delay(0)} d="M164 188V324" />
          <path className="brand-draw" pathLength={1} style={delay(220)} d="M348 190V236a80 80 0 0 1-80 80H164" />
          <circle className="brand-node" style={delay(80)} cx="164" cy="142" r="38" />
          <circle className="brand-node" style={delay(160)} cx="164" cy="370" r="38" />
        </g>
        <g className="brand-node" style={delay(520)}>
          <circle cx="348" cy="142" r="54" fill="currentColor" />
          <path d="M326 142l16 16 30-32" stroke="#3b82f6" strokeWidth="24" strokeLinecap="round" strokeLinejoin="round" />
        </g>
      </svg>
    </div>
  );
}
