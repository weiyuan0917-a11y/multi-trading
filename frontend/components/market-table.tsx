"use client";

import { useMemo, useState } from "react";
import { ArrowDownRight, ArrowUpRight, ArrowUpDown, BarChart3 } from "lucide-react";
import { flexRender, getCoreRowModel, getSortedRowModel, type ColumnDef, type SortingState, useReactTable } from "@tanstack/react-table";

export type MarketRow = {
  symbol: string;
  name: string;
  last: number;
  change_pct: number;
};

export function MarketTable({ title, rows }: { title: string; rows: MarketRow[] }) {
  const [sorting, setSorting] = useState<SortingState>([]);
  const columns = useMemo<ColumnDef<MarketRow>[]>(
    () => [
      {
        accessorKey: "name",
        header: "名称",
        cell: (info) => <span className="font-medium text-slate-100">{String(info.getValue() ?? "-")}</span>,
      },
      {
        accessorKey: "last",
        header: "最新价",
        cell: (info) => <span className="font-mono">{Number(info.getValue()).toFixed(2)}</span>,
      },
      {
        accessorKey: "change_pct",
        header: "涨跌幅",
        cell: (info) => {
          const value = Number(info.getValue());
          const positive = value >= 0;
          return <span className={`inline-flex items-center gap-1 font-mono ${positive ? "text-emerald-300" : "text-rose-300"}`}>
            {positive ? <ArrowUpRight size={14} /> : <ArrowDownRight size={14} />}
            {positive ? "+" : ""}{Number.isFinite(value) ? value.toFixed(2) : "-"}%
          </span>;
        },
      },
    ],
    []
  );
  const table = useReactTable({ data: rows, columns, state: { sorting }, onSortingChange: setSorting, getCoreRowModel: getCoreRowModel(), getSortedRowModel: getSortedRowModel() });

  return (
    <div className="table-card">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div className="inline-flex items-center gap-2 text-sm font-semibold text-slate-100"><BarChart3 size={16} className="text-teal-300" />{title}</div>
        <span className="text-[11px] text-slate-500">{rows.length} 个标的</span>
      </div>
      <div className="table-shell">
        <table className="min-w-full text-sm">
          <thead className="table-head">
            <tr className="text-left">
              {table.getHeaderGroups()[0]?.headers.map((header) => (
                <th key={header.id} className="px-3 py-2">
                  <button type="button" className="inline-flex items-center gap-1 hover:text-teal-200" onClick={header.column.getToggleSortingHandler()} title="点击排序">
                    {flexRender(header.column.columnDef.header, header.getContext())}
                    <ArrowUpDown size={12} className="text-slate-500" />
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {table.getRowModel().rows.map((row) => (
              <tr key={row.id} className="border-t border-slate-800/90">
                {row.getVisibleCells().map((cell) => <td key={cell.id} className="px-3 py-2">{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>)}
              </tr>
            ))}
            {!rows.length ? <tr><td colSpan={columns.length} className="px-3 py-6 text-center text-xs text-slate-500">暂无行情数据</td></tr> : null}
          </tbody>
        </table>
      </div>
    </div>
  );
}
