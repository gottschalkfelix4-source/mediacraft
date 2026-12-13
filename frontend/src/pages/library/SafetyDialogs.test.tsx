import { renderToStaticMarkup } from "react-dom/server";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { useQuery } from "@tanstack/react-query";
import { DeleteDialog } from "./DeleteDialog";
import { RenameDialog } from "./RenameDialog";

vi.mock("../../components/Modal", () => ({
  Modal: ({ children, footer }: { children: ReactNode; footer: ReactNode }) => <>{children}{footer}</>,
}));
vi.mock("../../components/Toast", () => ({ useToast: () => ({}) }));
vi.mock("@tanstack/react-query", () => ({ useQuery: vi.fn() }));

describe("Bibliothek", () => {
  it("sperrt das Löschen bei ausgeblendeten Titeln", () => {
    const render = (hiddenTitles: string[]) => renderToStaticMarkup(
      <DeleteDialog title="Löschen" path="Auswahl" hiddenTitles={hiddenTitles}
        onClose={vi.fn()} onConfirm={vi.fn()} />,
    );
    expect(render([])).not.toContain("disabled");
    const html = render(["Film A", "Film B"]);
    expect(html).toContain("Film A");
    expect(html).toContain("Film B");
    expect(html).toContain("disabled");
  });

  it("blockiert das Umbenennen bei einem Konflikt", () => {
    const render = (conflict?: string) => {
      vi.mocked(useQuery).mockReturnValue({
        data: [{ file_id: 1, existing: "a", new: "b", conflict }],
      } as ReturnType<typeof useQuery>);
      return renderToStaticMarkup(
        <RenameDialog load={vi.fn()} queryKey={[]} onApply={vi.fn()} onClose={vi.fn()} />,
      );
    };
    expect(render()).not.toContain("disabled");
    const html = render("Ziel belegt");
    expect(html).toContain("Ziel belegt");
    expect(html).toContain("disabled");
  });
});
