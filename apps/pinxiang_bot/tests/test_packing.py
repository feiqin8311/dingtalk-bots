#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""拼箱算法单测。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]

from apps.pinxiang_bot.packing import (  # noqa: E402
    LineItem,
    TEMPLATE1_SHEET,
    _build_line_items,
    compute_packing,
    load_packing_result_workbook,
    process_shipment_file,
    write_packing_workbook,
)

from .workbook_samples import write_shipment


def _item(**kwargs) -> LineItem:
    base = dict(
        shipment_sn="SP1",
        warehouse="青山湖仓库",
        sku="X",
        msku="X",
        product_name="",
        qty=1,
        units_per_box=10,
        box_weight_kg=10,
        length_cm=40,
        width_cm=30,
        height_cm=20,
    )
    base.update(kwargs)
    return LineItem(**base)


class PackingLogicTests(unittest.TestCase):
    def test_partial_b_solo_when_weight_ok(self):
        # 20/40, 单箱 17.5 → 单件 0.4375*20=8.75 ∈ [1,18] → B 单装
        result = compute_packing(
            [
                _item(
                    sku="801905N",
                    msku="801905",
                    qty=20,
                    units_per_box=40,
                    box_weight_kg=17.5,
                    length_cm=44,
                    width_cm=33.5,
                    height_cm=24,
                )
            ]
        )
        self.assertEqual(len(result.rows), 1)
        row = result.rows[0]
        self.assertEqual(row.qty, 20)
        self.assertEqual(row.units_per_box, 20)
        self.assertEqual(row.box_count, 1)
        self.assertAlmostEqual(row.box_weight_kg, 8.75, places=2)
        self.assertEqual(row.remark, "不足一箱改箱")

    def test_gt_one_prefer_all_in_one_when_weight_ok(self):
        # 47/40，整票约 17.7kg ∈ [1,18] → 优先拼 1 箱，不拆整数+余数
        result = compute_packing(
            [
                _item(
                    sku="801621",
                    qty=47,
                    units_per_box=40,
                    box_weight_kg=15.1,
                    length_cm=44,
                    width_cm=33.5,
                    height_cm=24,
                )
            ]
        )
        self.assertEqual(len(result.rows), 1)
        row = result.rows[0]
        self.assertEqual(row.remark, "整票拼1箱")
        self.assertEqual(row.qty, 47)
        self.assertEqual(row.units_per_box, 47)
        self.assertEqual(row.box_count, 1)
        self.assertAlmostEqual(row.box_weight_kg, 47 * 15.1 / 40, places=2)

    def test_non_integer_d_split(self):
        # 整票 235*17.5/60 ≈ 68.5kg >18 → 才走 D：整数原箱 + 余数
        result = compute_packing(
            [
                _item(
                    sku="80376351F1",
                    msku="80376351F1",
                    qty=235,
                    units_per_box=60,
                    box_weight_kg=17.5,
                    length_cm=54,
                    width_cm=31,
                    height_cm=18,
                )
            ]
        )
        by = {r.remark: r for r in result.rows}
        self.assertIn("原箱-整数部分", by)
        self.assertIn("余数改箱", by)
        self.assertEqual(by["原箱-整数部分"].qty, 180)
        self.assertEqual(by["原箱-整数部分"].box_count, 3)
        self.assertEqual(by["余数改箱"].qty, 55)

    def test_integer_excluded_from_sheet(self):
        result = compute_packing([_item(sku="A", qty=100, units_per_box=20, box_weight_kg=10)])
        self.assertEqual(len(result.rows), 0)
        self.assertEqual(len(result.all_rows), 1)
        self.assertEqual(result.all_rows[0].remark, "原箱")

    def test_multi_sku_combine_when_light(self):
        # 两 SKU 都极轻 → A 合箱
        result = compute_packing(
            [
                _item(sku="L1", msku="L1", qty=1, units_per_box=100, box_weight_kg=5, warehouse="W1"),
                _item(sku="L2", msku="L2", qty=1, units_per_box=100, box_weight_kg=5, warehouse="W1"),
            ]
        )
        # 单件重 0.05kg，合箱 0.1kg 仍 <1，但应合在一组
        self.assertEqual(len(result.rows), 2)
        self.assertTrue(all(r.remark == "多SKU合箱" for r in result.rows))
        self.assertEqual(result.rows[0].box_group_id, result.rows[1].box_group_id)
        self.assertAlmostEqual(result.rows[0].box_weight_kg, result.rows[1].box_weight_kg)

    def test_same_sku_keeps_warehouse_per_shipment(self):
        pack_header = [
            "发货单号",
            "SKU",
            "发货数量",
            "单箱数量",
            "箱子毛重（kg）",
            "箱子长度（cm）",
            "箱子宽度（cm）",
            "箱子高度（cm）",
        ]
        pack_rows = [
            pack_header,
            ["SP1", "80FD4011", 75, 3, 13.5, 39, 24, 35.5],
            [None, "80FD8010", 306, 18, 16.1, 39, 39, 25],
            ["SP2", "80FD4011", 123, 3, 13.5, 39, 24, 35.5],
        ]
        detail_header = ["发货单号", "发货仓库（单据）", "SKU", "MSKU", "品名", "发货量"]
        detail_rows = [
            detail_header,
            ["SP1", "杭州虚拟仓", "80FD4011", "80FD4011", "x", 75],
            [None, None, "80FD8010", "80FD8010", "y", 306],
            ["SP2", "青山湖仓库", "80FD4011", "80FD4011", "x", 123],
        ]
        items = _build_line_items(pack_rows, detail_rows, {})
        self.assertEqual(
            [(i.shipment_sn, i.warehouse, i.sku, i.qty) for i in items],
            [
                ("SP1", "杭州虚拟仓", "80FD4011", 75.0),
                ("SP1", "杭州虚拟仓", "80FD8010", 306.0),
                ("SP2", "青山湖仓库", "80FD4011", 123.0),
            ],
        )

    def test_detail_warehouse_overrides_document_and_packing_warehouses(self):
        pack_rows = [
            ["发货单号", "发货仓库（单据）", "SKU", "发货数量", "单箱数量", "箱子毛重（kg）"],
            ["SP1", "装箱信息仓", "A", 5, 100, 10],
            [None, None, "B", 5, 100, 10],
            [None, None, "C", 5, 100, 10],
        ]
        detail_rows = [
            ["发货单号", "发货仓库（单据）", "发货仓库（单据明细）", "SKU", "发货量", "调出量"],
            ["SP1", "单据仓", " 良品仓 ", "A", 5, 1],
            [None, None, "杭州虚拟仓", "B", 5, 2],
            [None, None, None, "C", 5, 3],
        ]
        result = compute_packing(_build_line_items(pack_rows, detail_rows, {}))
        self.assertEqual([(row.warehouse, row.qty) for row in result.rows], [
            ("良品仓", 5), ("杭州虚拟仓", 5), ("装箱信息仓", 5),
        ])
        self.assertEqual(len({row.box_group_id for row in result.rows}), 3)

    def test_different_warehouse_not_combined(self):
        result = compute_packing(
            [
                _item(sku="L1", qty=1, units_per_box=100, box_weight_kg=5, warehouse="W1"),
                _item(sku="L2", qty=1, units_per_box=100, box_weight_kg=5, warehouse="W2"),
            ]
        )
        self.assertEqual(len(result.rows), 2)
        self.assertNotEqual(result.rows[0].box_group_id, result.rows[1].box_group_id)
        self.assertTrue(all(r.remark == "不足一箱改箱" for r in result.rows))

    def test_borrow_when_remainder_too_light(self):
        # 整票 201×0.1=20.1kg >18 → 不走 C；拆 2 原箱 + 余数 1 件(0.1kg) → 借箱
        result = compute_packing(
            [
                _item(
                    sku="B1",
                    qty=201,
                    units_per_box=100,
                    box_weight_kg=10,
                    length_cm=40,
                    width_cm=30,
                    height_cm=20,
                )
            ]
        )
        remarks = {r.remark for r in result.rows}
        self.assertIn("借箱合并", remarks)
        # 整数部分被借走 1 箱后剩 1 箱，不出现 0 箱行
        self.assertFalse(any(r.remark == "原箱-整数部分" and r.box_count < 1 for r in result.rows))
        by = {r.remark: r for r in result.rows}
        self.assertEqual(by["原箱-整数部分"].box_count, 1)
        self.assertEqual(by["借箱合并"].qty, 101)

    def test_borrow_stays_in_warehouse_when_sku_is_shared(self):
        result = compute_packing([
            _item(shipment_sn="SP1", warehouse="良品仓", qty=210, units_per_box=100),
            _item(shipment_sn="SP2", warehouse="杭州虚拟仓", qty=201, units_per_box=100),
        ])
        self.assertEqual([(row.warehouse, row.qty) for row in result.rows if row.remark == "借箱合并"], [
            ("杭州虚拟仓", 101),
        ])
        for warehouse, qty in [("良品仓", 210), ("杭州虚拟仓", 201)]:
            self.assertEqual(sum(row.qty for row in result.rows if row.warehouse == warehouse), qty)

    def test_small_volume_uses_20_cube(self):
        # 很小体积 → 20³
        result = compute_packing(
            [
                _item(
                    sku="S",
                    qty=1,
                    units_per_box=1000,
                    box_weight_kg=10,
                    length_cm=10,
                    width_cm=10,
                    height_cm=10,
                )
            ]
        )
        row = result.rows[0]
        # 单件体积 1，箱体积 1 < 10000
        self.assertEqual(row.length_cm, 20)
        self.assertEqual(row.width_cm, 20)
        self.assertEqual(row.height_cm, 20)

    def test_result_basename_joins_shipment_sns(self):
        result = compute_packing(
            [
                _item(shipment_sn="SP260722004", sku="A", qty=5, units_per_box=10, box_weight_kg=10),
                _item(shipment_sn="SP260722005", sku="B", qty=5, units_per_box=10, box_weight_kg=10),
                _item(shipment_sn="SP260722004", sku="C", qty=5, units_per_box=10, box_weight_kg=10),
                _item(shipment_sn="SP260722006", sku="D", qty=5, units_per_box=10, box_weight_kg=10),
            ]
        )
        self.assertEqual(
            result.shipment_sns,
            ["SP260722004", "SP260722005", "SP260722006"],
        )
        self.assertEqual(
            result.result_basename(),
            "SP260722004 SP260722005 SP260722006 拼箱数据",
        )

    def test_result_basename_fallback(self):
        result = compute_packing([])
        self.assertEqual(result.result_basename(fallback="发货单-xxx"), "发货单-xxx 拼箱数据")

    def test_sample_shipment_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = process_shipment_file(write_shipment(Path(tmp) / "shipment.xlsx"))
            self.assertEqual([r.sku for r in result.rows], ["PART"])
            self.assertEqual(result.shipment_sns, ["SPTEST1"])
            self.assertEqual((result.country, result.store_name, result.logistics_channel), ("美国", "测试店铺", "测试渠道"))
            out = write_packing_workbook(result, Path(tmp) / "out.xlsx")
            self.assertEqual([r.sku for r in load_packing_result_workbook(out).rows], ["PART"])

    def test_template1_sheet_full_before_partial(self):
        result = compute_packing(
            [
                _item(sku="FULL", qty=100, units_per_box=20, box_weight_kg=10),
                _item(sku="PART", qty=5, units_per_box=20, box_weight_kg=10),
            ]
        )
        from apps.pinxiang_bot.packing import _build_template1_rows

        items = [
            _item(sku="FULL", qty=100, units_per_box=20, box_weight_kg=10, length_cm=40, width_cm=30, height_cm=20),
            _item(sku="PART", qty=5, units_per_box=20, box_weight_kg=10, length_cm=40, width_cm=30, height_cm=20),
        ]
        t1 = _build_template1_rows(items, "美国")
        self.assertEqual([r.sku for r in t1], ["FULL", "PART"])
        self.assertTrue(t1[0].is_full_box)
        self.assertFalse(t1[1].is_full_box)
        self.assertEqual(t1[0].box_count, 5)
        self.assertIsNone(t1[1].units_per_box)

        result.country = "美国"
        result.template1_rows = t1
        with tempfile.TemporaryDirectory() as tmp:
            out = write_packing_workbook(result, Path(tmp) / "out.xlsx")
            loaded = load_packing_result_workbook(out)
            self.assertEqual(len(loaded.template1_rows), 2)
            self.assertEqual(loaded.template1_rows[0].sku, "FULL")
            self.assertTrue(loaded.template1_rows[0].is_full_box)
            self.assertEqual(loaded.template1_rows[1].sku, "PART")
            self.assertFalse(loaded.template1_rows[1].is_full_box)
            from openpyxl import load_workbook

            wb = load_workbook(out, data_only=True)
            self.assertIn(TEMPLATE1_SHEET, wb.sheetnames)
            ws = wb[TEMPLATE1_SHEET]
            self.assertEqual(ws.cell(2, 1).value, "是")
            self.assertEqual(ws.cell(3, 1).value, "否")
            self.assertIsNone(ws.cell(3, 5).value)
            wb.close()

    def test_template1_preserves_quantities_and_full_box_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = process_shipment_file(write_shipment(Path(tmp) / "shipment.xlsx"))
        self.assertEqual(
            [(r.is_full_box, r.sku, r.qty, r.units_per_box) for r in result.template1_rows],
            [(True, "FULL", 40, 20), (False, "PART", 5, None)],
        )


if __name__ == "__main__":
    unittest.main()
