import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, type LibraryEntry, type LibraryKind } from "../../api";
import type { Movie, Series } from "../../types";
import { ErrorBox, Loading } from "../../components/ui";

type Props<K extends LibraryKind> = {
  kind: K;
  entries: LibraryEntry[];
  table?: boolean;
  children: (item: K extends "movies" ? Movie : Series) => ReactNode;
};

// Align batches with complete grid rows, including after a viewport resize.
export function LibraryWindow<K extends LibraryKind>(props: Props<K>) {
  const marker = useRef<HTMLDivElement>(null);
  const [columns, setColumns] = useState(0);
  useLayoutEffect(() => {
    const grid = marker.current?.parentElement;
    if (!grid) return;
    const measure = () => setColumns(getComputedStyle(grid).gridTemplateColumns.split(" ").length);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(grid);
    return () => observer.disconnect();
  }, [props.table]);
  const size = props.table ? 48 : Math.min(100, Math.max(1, Math.floor(48 / Math.max(columns, 1))) * columns);
  const blocks = [];
  if (size) {
    for (let i = 0; i < props.entries.length; i += size) {
      blocks.push(<Block {...props} key={`${columns}-${i}`} entries={props.entries.slice(i, i + size)}
        columns={columns} first={i === 0} />);
    }
  }
  return <>{!props.table && <div hidden ref={marker} />}{blocks}</>;
}

function Block<K extends LibraryKind>({ kind, entries, table, children, first, columns }:
  Props<K> & { first: boolean; columns: number }) {
  const ref = useRef<HTMLElement | null>(null);
  const [visible, setVisible] = useState(first);
  const [height, setHeight] = useState(0);
  useEffect(() => {
    const el = ref.current!;
    const observer = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting && el.contains(document.activeElement)) return;
      setVisible(entry.isIntersecting);
    }, { rootMargin: "900px 0px" });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const reserve = height || (table ? entries.length * 46 : Math.ceil(entries.length / columns) * 295);
  const placeholder = (message?: ReactNode) => table
    ? <tr><td colSpan={11} style={{ height: reserve }}>{message}</td></tr>
    : <div style={{ gridColumn: "1 / -1", height: reserve }}>{message}</div>;
  const body = visible
    ? <VisibleBlock kind={kind} entries={entries} container={ref} setHeight={setHeight} placeholder={placeholder}>
        {children}
      </VisibleBlock>
    : placeholder();
  if (table) return <tbody ref={(el) => { ref.current = el; }}>{body}</tbody>;
  return (
    <div ref={(el) => { ref.current = el; }} style={{
      gridColumn: "1 / -1", display: "grid", gridTemplateColumns: "subgrid", gap: "inherit",
    }}>
      {body}
    </div>
  );
}

// Only visible blocks subscribe to the cache, so old detail data can be collected.
function VisibleBlock<K extends LibraryKind>({ kind, entries, children, container, setHeight, placeholder }: Props<K> & {
  container: { current: HTMLElement | null };
  setHeight: (height: number) => void;
  placeholder: (message?: ReactNode) => ReactNode;
}) {
  const ids = entries.map((x) => x.id);
  const { data, error } = useQuery({
    queryKey: [kind, "details", ids], queryFn: () => api.details(kind, ids),
    staleTime: 30_000, gcTime: 60_000,
  });
  useEffect(() => {
    const el = container.current;
    if (!el || !data) return;
    const observer = new ResizeObserver(() => setHeight(el.offsetHeight));
    observer.observe(el);
    return () => observer.disconnect();
  }, [container, data, setHeight]);
  if (!data) return placeholder(error ? <ErrorBox error={error} /> : <Loading />);
  return data.map((item) => children(item as Parameters<typeof children>[0]));
}
