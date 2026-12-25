import { useEffect } from "react";
import { Rail } from "../ui/Rail.tsx";
import { Chat } from "./Chat.tsx";
import { Notices } from "./Notices.tsx";
import "../styles/nitt.css";

export default function NittPage() {
  useEffect(() => {
    document.title = "Lynx: NIT Trichy";
  }, []);
  return (
    <>
      <Rail />
      <main className="hub">
        <Chat />
        <Notices />
      </main>
    </>
  );
}
