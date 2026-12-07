import { redirect } from "next/navigation";

// The store page is the only page for now; the staff dashboard comes in Step 7.2.
export default function Home() {
  redirect("/store");
}
