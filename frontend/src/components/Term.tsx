import Link from "next/link";
import type { ReactNode } from "react";
import { GLOSSARY, type TradingTerm } from "@/lib/glossary";

export function Term({ name, children }: { name: TradingTerm; children?: ReactNode }) {
  const [label, definition] = GLOSSARY[name];
  return <span className="trading-term">{children ?? label}<details>
    <summary aria-label={`Explain ${label}`}>?</summary>
    <span className="term-definition">{definition} <Link href={`/glossary#${name}`}>Glossary</Link></span>
  </details></span>;
}
