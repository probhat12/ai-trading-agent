export function PlaceholderPage({ title, eyebrow, description }: { title: string; eyebrow: string; description: string }) {
  return <section className="page-content placeholder-page">
    <div className="page-heading"><div><span className="eyebrow">{eyebrow}</span><h1>{title}</h1><p>{description}</p></div></div>
    <div className="placeholder-panel"><span className="placeholder-symbol" aria-hidden="true">✳</span><div><strong>Workspace section</strong><p>This view is part of the staged dashboard foundation. Its data and interactions will be added in a later phase.</p></div><span className="coming-tag">FOUNDATION</span></div>
  </section>;
}
