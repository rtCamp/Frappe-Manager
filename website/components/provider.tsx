'use client';
import SearchDialog from '@/components/search';
import { RootProvider } from 'fumadocs-ui/provider/next';
import { type ReactNode } from 'react';

export function Provider({ children }: { children: ReactNode }) {
  return (
    // Light by default: the rtCamp palette is a paper brand, and a visitor
    // whose OS is dark still gets the branded first impression; the toggle
    // and their explicit choice (persisted) win thereafter.
    <RootProvider search={{ SearchDialog }} theme={{ defaultTheme: 'light' }}>
      {children}
    </RootProvider>
  );
}
