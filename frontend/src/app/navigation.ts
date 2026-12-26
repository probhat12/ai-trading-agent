export const navigation = [
  { to: '/', label: 'Dashboard', shortLabel: 'Home', icon: 'grid' },
  { to: '/market', label: 'Market overview', shortLabel: 'Market', icon: 'chart' },
  { to: '/charts', label: 'Charts', shortLabel: 'Charts', icon: 'candles' },
  { to: '/predictions', label: 'Predictions', shortLabel: 'Predict', icon: 'target' },
  { to: '/signals', label: 'Latest Signals', shortLabel: 'Signals', icon: 'pulse' },
  { to: '/scanner', label: 'Scanner', shortLabel: 'Scanner', icon: 'scan' },
  { to: '/news', label: 'News', shortLabel: 'News', icon: 'news' },
  { to: '/whales', label: 'Whales', shortLabel: 'Whales', icon: 'whale' },
  { to: '/perpetuals', label: 'Perpetuals', shortLabel: 'Perps', icon: 'perps' },
  { to: '/analytics', label: 'Analytics', shortLabel: 'Analytics', icon: 'chart' },
  { to: '/referral', label: 'Referrals', shortLabel: 'Referrals', icon: 'card' },
  { to: '/pricing', label: 'Pricing', shortLabel: 'Pricing', icon: 'card' },
  { to: '/billing', label: 'Billing', shortLabel: 'Billing', icon: 'card' },
  { to: '/admin', label: 'Admin', shortLabel: 'Admin', icon: 'shield', adminOnly: true },
] as const;

export type NavigationPath = (typeof navigation)[number]['to'];
