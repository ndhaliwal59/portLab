import { useEffect, useState } from "react";
import { RunsPage } from "./pages/RunsPage";
import { RunPage } from "./pages/RunPage";

function useHashRoute(): string {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const update = () => setHash(window.location.hash);
    window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, []);
  return hash;
}

export default function App() {
  const route = useHashRoute();

  const match = route.match(/^#\/run\/(.+)$/);
  return (
    <main className="app">
      <div className="topbar">
        <a href="#/" className="brand">
          PortLab
        </a>
      </div>
      {match ? <RunPage key={match[1]} jobId={decodeURIComponent(match[1])} /> : <RunsPage />}
    </main>
  );
}
