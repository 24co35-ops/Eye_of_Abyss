import type { Metadata } from "next";
import "./globals.css";
import NavBar from "@/components/NavBar";

export const metadata: Metadata = {
  title: "Eye of Abyss — Cybercrime Intelligence Suite",
  description:
    "Converges voice deepfake detection, dark web attribution, and crypto forensics into tamper-proof case files.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  const isDemo = process.env.NEXT_PUBLIC_DEMO === "1";
  return (
    <html lang="en">
      <body>
        {isDemo && (
          <div className="w-full bg-red-700 text-white text-center text-xs font-mono font-bold py-1.5 px-4 tracking-wider">
            SIMULATED DATA — NOT EVIDENCE (NEXT_PUBLIC_DEMO=1)
          </div>
        )}
        <NavBar />
        {children}
      </body>
    </html>
  );
}
