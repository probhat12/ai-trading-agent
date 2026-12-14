/** Public brand identity shared by the app shell, login page and metadata. */
export const BRAND_NAME = 'BANKRUPT AI';
export const BRAND_TAGLINE = 'We analyze the market. You decide your fate.';

export function BrandMark() {
  return <span className="brand-mark" aria-hidden="true"><span /><span /><span /></span>;
}

export function BrandLockup({ tagline = 'AI MARKET INTELLIGENCE' }: { tagline?: string | null }) {
  return <span className="brand-lockup">
    <BrandMark />
    <span className="brand-copy">
      <strong>BANKRUPT <em>AI</em></strong>
      {tagline && <small>{tagline}</small>}
    </span>
  </span>;
}
