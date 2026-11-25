export const navigation = [
  { to: '/', label: 'Dashboard', shortLabel: 'Home', icon: 'grid' },
  { to: '/signals', label: 'Signals', shortLabel: 'Signals', icon: 'pulse' },
  { to: '/news', label: 'News', shortLabel: 'News', icon: 'news' },
  { to: '/whales', label: 'Whales', shortLabel: 'Whales', icon: 'whale' },
  { to: '/analytics', label: 'Analytics', shortLabel: 'Analytics', icon: 'chart' },
] as const;

export type NavigationPath = (typeof navigation)[number]['to'];
