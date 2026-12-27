import { Geist, Geist_Mono } from "next/font/google";

// The app's two fonts, for the root layout and global-error.tsx, which renders its own document.
const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

// The classes that define `--font-geist-sans` and `--font-geist-mono` on <html>.
export const fontVariables = `${geistSans.variable} ${geistMono.variable}`;
