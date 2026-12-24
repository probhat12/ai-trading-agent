export const navigation = [
  { to: '/', label: 'Dashboard', shortLabel: 'Home', icon: 'grid' },
  { to: '/charts', label: 'Charts', shortLabel: 'Charts', icon: 'candles' },
  { to: '/predictions', label: 'Predictions', shortLabel: 'Predict', icon: 'target' },
  { to: '/scanner', label: 'Scanner', shortLabel: 'Scan', icon: 'scan' },
  { to: '/signals', label: 'Signals', shortLabel: 'Signals', icon: 'pulse' },
  { to: '/news', label: 'News', shortLabel: 'News', icon: 'news' },
  { to: '/whales', label: 'Whales', shortLabel: 'Whales', icon: 'whale' },
  { to: '/perpetuals', label: 'Perpetuals', shortLabel: 'Perps', icon: 'perps' },
  { to: '/analytics', label: 'Analytics', shortLabel: 'Analytics', icon: 'chart' },
  { to: '/billing', label: 'Billing', shortLabel: 'Billing', icon: 'card' },
  { to: '/admin', label: 'Admin', shortLabel: 'Admin', icon: 'shield', adminOnly: true },
] as const;

export type NavigationPath = (typeof navigation)[number]['to'];
