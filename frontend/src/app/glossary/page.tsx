import { GLOSSARY } from "@/lib/glossary";

export default function GlossaryPage() {
  return <div className="stack"><div className="page-head"><div><h1>Trading terms, plainly</h1><p className="muted">The question mark next to a term opens its definition without leaving the page.</p></div></div>
    {Object.entries(GLOSSARY).map(([id, [label, definition]]) => <section className="panel" key={id} id={id}><h2>{label}</h2><p>{definition}</p></section>)}
  </div>;
}
