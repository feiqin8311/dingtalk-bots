from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]

from apps.lcl_bot.processor import PackingBoxProcessor  # noqa: E402


class LclPackMergeTest(unittest.TestCase):
    def test_same_sku_across_shipments_is_not_duplicated(self):
        invoice = pd.DataFrame(
            {
                "发货单号": ["SP1", None, "SP2"],
                "SKU": [801801, 801612, 801801],
                "发货数量": [120, 240, 1000],
            }
        )
        invoice["发货单号"] = invoice["发货单号"].ffill()
        pack = pd.DataFrame(
            {
                "发货单号": ["SP1", None, "SP2"],
                "SKU": [801801, 801612, 801801],
                "总重量（kg）-箱子": [13.5, 16.8, 94.5],
                "总体积（m³）-箱子": [0.03, 0.02, 0.20],
                "箱子毛重（kg）": [13.5, 16.8, 13.5],
                "单箱数量": [160, 120, 160],
                "箱子长度（cm）": [38, 30, 38],
                "箱子宽度（cm）": [30, 25, 30],
                "箱子高度（cm）": [25, 20, 25],
            }
        )

        merged = PackingBoxProcessor._merge_invoice_with_pack_info(invoice, pack)

        self.assertEqual(len(merged), 3)
        sku_rows = merged[merged["SKU"] == 801801]
        self.assertEqual(len(sku_rows), 2)
        self.assertCountEqual(sku_rows["发货单号"].tolist(), ["SP1", "SP2"])
        self.assertCountEqual(sku_rows["发货数量"].tolist(), [120, 1000])

    def test_load_keeps_one_row_per_warehouse_for_shared_sku(self):
        invoice = pd.DataFrame(
            {
                "发货单号": ["SP260916040", None, "SP260916039"],
                "发货仓库（单据）": ["青山湖仓库", None, "良品仓"],
                "品名": ["3pc地毯割刀OMT", "other", "3pc地毯割刀OMT"],
                "SKU": [801801, 801612, 801801],
                "包装规格": ["13.50x1.00x8.50", "16.00x11.80x3.00", "13.50x1.00x8.50"],
                "单品毛重": [80.0, 140.0, 80.0],
                "发货量": [120, 240, 1000],
            }
        )
        pack = pd.DataFrame(
            {
                "发货单号": ["SP260916040", None, "SP260916039"],
                "SKU": [801801, 801612, 801801],
                "发货数量": [120, 240, 1000],
                "单箱数量": [160, 120, 160],
                "箱子毛重（kg）": [13.5, 16.8, 13.5],
                "箱子长度（cm）": [38, 30, 38],
                "箱子宽度（cm）": [30, 25, 30],
                "箱子高度（cm）": [25, 20, 25],
                "CBM（m³）-箱子": [0.03, 0.02, 0.20],
                "总重量（kg）-箱子": [13.5, 16.8, 94.5],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shipment.xlsx"
            with pd.ExcelWriter(path) as writer:
                invoice.to_excel(writer, sheet_name="发货单详情", index=False)
                pack.to_excel(writer, sheet_name="装箱信息", index=False)

            processor = PackingBoxProcessor(str(path), str(Path(tmp) / "out.xlsx"))
            loaded = processor._load_and_preprocess_data()

            invoice["发货仓库（单据明细）"] = [" 良品仓 ", "杭州虚拟仓", None]
            invoice["调出量"] = [1, 2, 3]
            with pd.ExcelWriter(path) as writer:
                invoice.to_excel(writer, sheet_name="发货单详情", index=False)
                pack.to_excel(writer, sheet_name="装箱信息", index=False)
            result = processor.process()

        sku_rows = loaded[loaded["SKU"].astype(str) == "801801"]
        self.assertEqual(len(sku_rows), 2)
        self.assertCountEqual(sku_rows["发货仓库（单据）"].tolist(), ["青山湖仓库", "良品仓"])
        self.assertCountEqual(sku_rows["发货数量"].tolist(), [120, 1000])
        self.assertEqual(result.groupby("发货仓库（单据）")["发货数量"].sum().to_dict(), {
            "良品仓": 1120,
            "杭州虚拟仓": 240,
        })
        self.assertTrue(all(
            row["小组名称"].startswith(f'{row["发货仓库（单据）"]}-')
            for _, row in result.iterrows()
        ))
    def test_collapse_keeps_same_sku_from_two_groups(self):
        expanded = pd.DataFrame(
            {
                "SKU": ["801801", "801801", "801612"],
                "小组名称": ["良品仓-第1组", "青山湖仓库-第2组", "良品仓-第3组"],
                "良品仓-第1组单份数量1": [125, "", ""],
                "青山湖仓库-第2组单份数量1": ["", 24, ""],
                "良品仓-第3组单份数量1": ["", "", 48],
            }
        )
        amazon = pd.DataFrame({"SKU": ["801801", "801612"]})
        out = PackingBoxProcessor._collapse_sku_box_columns(expanded, amazon)
        self.assertEqual(list(out["SKU"]), ["801801", "801612"])
        self.assertEqual(out.loc[0, "良品仓-第1组单份数量1"], 125)
        self.assertEqual(out.loc[0, "青山湖仓库-第2组单份数量1"], 24)
        self.assertEqual(out.loc[1, "良品仓-第3组单份数量1"], 48)

    def test_floor_non_integer_share_quantity_and_total(self):
        processor = PackingBoxProcessor("in.xlsx", "out.xlsx")
        df = pd.DataFrame(
            {
                "SKU": ["80375221", "801801", "tiny"],
                "发货数量": [74, 1000, 4],
                "单箱数量": [60, 125, 10],
                "箱数": [74 / 60, 8.0, 0.4],
                "是否拼箱": ["拼箱", "拼箱", "拼箱"],
                "_force_packing": [False, True, False],
            }
        )

        out = processor._floor_non_integer_share_quantities(df)
        hit = out.loc[out["SKU"] == "80375221"].iloc[0]
        self.assertEqual(hit["发货数量"], 70)
        self.assertEqual(processor._determine_units_per_box_for_packing(hit), 14)

        forced = out.loc[out["SKU"] == "801801"].iloc[0]
        self.assertEqual(forced["发货数量"], 1000)
        self.assertEqual(processor._determine_units_per_box_for_packing(forced), 125)

        tiny = out.loc[out["SKU"] == "tiny"].iloc[0]
        self.assertEqual(tiny["发货数量"], 4)

    def test_packing_result_columns_drop_internal_fields(self):
        processor = PackingBoxProcessor("in.xlsx", "out.xlsx")
        cols = processor._get_output_columns(include_warehouse=True)
        self.assertEqual(
            cols,
            [
                "SKU",
                "发货仓库（单据）",
                "发货数量",
                "是否拼箱",
                "单份数量",
                "小组名称",
                "实际箱数",
                "单箱重量",
                "单箱理论长",
                "单箱理论宽",
                "单箱理论高",
            ],
        )
        dropped = {
            "品名",
            "箱数",
            "单品毛重（g）",
            "箱子毛重（kg）",
            "单品长（cm）",
            "单品宽（cm）",
            "单品高（cm）",
            "备注",
            "单份总重量",
            "重量差",
            "单品体积",
            "单份体积",
            "单箱体积",
        }
        self.assertTrue(dropped.isdisjoint(cols))

    def test_resolve_amazon_packaging_sheet_english_and_chinese(self):
        self.assertEqual(
            PackingBoxProcessor.resolve_amazon_packaging_sheet(
                ["Instructions", "Box packing information", "Metadata"]
            ),
            "Box packing information",
        )
        self.assertEqual(
            PackingBoxProcessor.resolve_amazon_packaging_sheet(["包装箱包装信息"]),
            "包装箱包装信息",
        )
        with self.assertRaises(ValueError) as ctx:
            PackingBoxProcessor.resolve_amazon_packaging_sheet(["Instructions", "Metadata"])
        self.assertIn("Box packing information", str(ctx.exception))

    def test_insert_amazon_packaging_english_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            amazon_path = Path(tmp) / "en.xlsx"
            _write_sta_packaging_stub(
                amazon_path,
                sheet_name="Box packing information",
                skus=[("804016", 700), ("804020", 400)],
                labels=("Name of box", "Box weight (lb):", "Box width (inch):", "Box length (inch):", "Box height (inch):"),
            )
            merge = pd.DataFrame(
                {
                    "SKU": ["804020", "804016"],
                    "发货数量": [400, 700],
                    "单份数量": [80, 100],
                    "小组名称": ["杭州虚拟仓-第1组", "杭州虚拟仓-第3组"],
                    "实际箱数": [5, 7],
                    "单箱重量": [17975.0, 12640.0],
                    "单箱理论长": [32.0, 29.0],
                    "单箱理论宽": [25.0, 38.0],
                    "单箱理论高": [54.94, 31.0],
                }
            )
            processor = PackingBoxProcessor("in.xlsx", "out.xlsx")
            processor.insert_data_to_amazon_packaging(str(amazon_path), merge)

            wb = load_workbook(amazon_path, data_only=True)
            ws = wb["Box packing information"]
            self.assertEqual(ws.cell(5, 13).value, "Box 1 quantity")
            self.assertEqual(ws.cell(9, 13).value, "P1 - B1")
            self.assertIsNotNone(ws.cell(10, 13).value)
            self.assertEqual(ws.cell(6, 11).value, 700)
            # 第1组 5 箱在前，第3组 7 箱在后；804016 应写在 M+5 起
            self.assertEqual(ws.cell(6, 18).value, 100)
            self.assertEqual(ws.cell(7, 13).value, 80)
            wb.close()

    def test_same_shipment_duplicate_sku_rows_do_not_cartesian_multiply(self):
        invoice = pd.DataFrame(
            {
                "发货单号": ["SP261222003", None, None],
                "发货仓库（单据）": ["多仓库发货", None, None],
                "发货仓库（单据明细）": ["良品仓", "良品仓", "良品仓"],
                "品名": ["3pc地毯割刀OMT", "3pc地毯割刀OMT", "其他"],
                "SKU": [801801, " 801801 ", 80989103],
                "包装规格": ["13.50x1.00x8.50", "13.50x1.00x8.50", "7.30x7.50x2.00"],
                "单品毛重": [80.0, 80.0, 55.0],
                "发货量": [2080, 139, 600],
            }
        )
        pack = pd.DataFrame(
            {
                "发货单号": ["SP261222003", None, None],
                "SKU": ["801801", 801801, "80989103"],
                "发货数量": [2080, 139, 600],
                "单箱数量": [160, 160, 200],
                "箱数": [13, 1, 3],
                "箱子毛重（kg）": [13.5, 13.5, 11.6],
                "箱子长度（cm）": [38.0, 38.0, 45.5],
                "箱子宽度（cm）": [30.0, 30.0, 24.0],
                "箱子高度（cm）": [25.0, 25.0, 37.0],
                "CBM（m³）-箱子": [0.03, 0.03, 0.04],
                "总重量（kg）-箱子": [175.5, 13.5, 34.8],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dup_sku.xlsx"
            with pd.ExcelWriter(path) as writer:
                invoice.to_excel(writer, sheet_name="发货单详情", index=False)
                pack.to_excel(writer, sheet_name="装箱信息", index=False)

            processor = PackingBoxProcessor(str(path), str(Path(tmp) / "out.xlsx"))
            result = processor.process()

        self.assertEqual(len(result), 3)
        sku_801801 = result[result["SKU"].astype(str).str.strip() == "801801"]
        self.assertEqual(len(sku_801801), 2)
        self.assertCountEqual(sku_801801["发货数量"].tolist(), [2080, 135])
        self.assertCountEqual(sku_801801["是否拼箱"].tolist(), ["不拼箱", "拼箱"])
        self.assertTrue(result["单箱重量"].notna().all())
        self.assertTrue((result["单箱理论高"] > 0).all())

    def test_missing_pack_info_raises_instead_of_poisoning_groups(self):
        invoice = pd.DataFrame(
            {
                "发货单号": ["SP1", None],
                "发货仓库（单据明细）": ["良品仓", "良品仓"],
                "品名": ["A", "B"],
                "SKU": ["801801", "801103"],
                "包装规格": ["10x10x2", "10x10x2"],
                "单品毛重": [80.0, 90.0],
                "发货量": [2080, 85],
            }
        )
        pack = pd.DataFrame(
            {
                "发货单号": ["SP1"],
                "SKU": ["801801"],
                "发货数量": [2080],
                "单箱数量": [160],
                "箱子毛重（kg）": [13.5],
                "箱子长度（cm）": [38.0],
                "箱子宽度（cm）": [30.0],
                "箱子高度（cm）": [25.0],
                "CBM（m³）-箱子": [0.03],
                "总重量（kg）-箱子": [175.5],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing_pack.xlsx"
            with pd.ExcelWriter(path) as writer:
                invoice.to_excel(writer, sheet_name="发货单详情", index=False)
                pack.to_excel(writer, sheet_name="装箱信息", index=False)

            processor = PackingBoxProcessor(str(path), str(Path(tmp) / "out.xlsx"))
            with self.assertRaises(ValueError) as ctx:
                processor.process()

        self.assertIn("801103", str(ctx.exception))

    def test_missing_cbm_falls_back_to_box_dimensions(self):
        invoice = pd.DataFrame(
            {
                "发货单号": ["SP1"],
                "发货仓库（单据明细）": ["良品仓"],
                "品名": ["A"],
                "SKU": ["801103"],
                "包装规格": ["10x10x2"],
                "单品毛重": [90.0],
                "发货量": [85],
            }
        )
        pack = pd.DataFrame(
            {
                "发货单号": ["SP1"],
                "SKU": ["801103"],
                "发货数量": [85],
                "单箱数量": [120],
                "箱子毛重（kg）": [11.88],
                "箱子长度（cm）": [32.0],
                "箱子宽度（cm）": [32.0],
                "箱子高度（cm）": [37.0],
                "CBM（m³）-箱子": [None],
                "总重量（kg）-箱子": [11.88],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cbm_fallback.xlsx"
            with pd.ExcelWriter(path) as writer:
                invoice.to_excel(writer, sheet_name="发货单详情", index=False)
                pack.to_excel(writer, sheet_name="装箱信息", index=False)

            processor = PackingBoxProcessor(str(path), str(Path(tmp) / "out.xlsx"))
            result = processor.process()

        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(float(result.loc[0, "单箱重量"]), 1683.0, places=2)
        self.assertGreater(float(result.loc[0, "单箱理论高"]), 0)

    def test_hangzhou_kongqi_grouping_enforces_volume_limit(self):
        invoice = pd.DataFrame(
            {
                "发货单号": ["SP261230007"] + [None] * 12,
                "发货仓库（单据）": ["多仓库发货"] + [None] * 12,
                "发货仓库（单据明细）": ["杭州虚拟仓"] * 13,
                "品名": [
                    "11/16inch浅孔英制硬质合金孔钻17mm",
                    "硬质合金孔钻6件套",
                    "浅孔硬质英制合金孔钻中心钻1件",
                    "27mm浅孔英制硬质合金开孔器",
                    "英制浅孔5mm硬质合金开孔器2-1/2\"",
                    "54mm浅孔英制硬质合金开孔器",
                    "硬质合金孔钻9件套",
                    "35mm浅孔英制硬质合金开孔器 3pcs",
                    "22mm浅孔英制硬质合金开孔器 3pcs",
                    "25mm浅孔英制硬质合金开孔器 3pcs",
                    "19mm浅孔英制硬质合金开孔器 3pcs",
                    "29mm浅孔英制硬质合金开孔器 3pcs",
                    "14mm浅孔英制硬质合金开孔器 3pcs",
                ],
                "SKU": [
                    "804013", "804201", "804041", "804019", "804065", "804036",
                    "80421002NA", "804074", "804071", "804072", "804070", "804073", "804069",
                ],
                "包装规格": [
                    "3.50x11.50x5.00", "18.40x11.40x5.40", "5.00x0.60x0.60", "3.50x11.50x5.00",
                    "6.50x6.50x7.00", "8.50x14.00x11.00", "26.00x13.00x6.00", "14.50x12.50x7.50",
                    "12.50x10.50x6.00", "14.50x12.50x7.50", "12.50x10.50x6.00", "14.50x12.50x7.50",
                    "12.50x10.50x6.00",
                ],
                "单品毛重": [108.0, 635.0, 14.0, 121.0, 383.0, 294.0, 1500.0, 480.0, 360.0, 400.0, 360.0, 420.0, 350.0],
                "发货量": [5, 140, 50, 10, 10, 10, 35, 50, 50, 50, 50, 50, 50],
            }
        )
        pack = pd.DataFrame(
            {
                "发货单号": ["SP261230007"] + [None] * 12,
                "SKU": invoice["SKU"].tolist(),
                "发货数量": invoice["发货量"].tolist(),
                "单箱数量": [100, 20, 200, 100, 48, 70, 7, 24, 48, 24, 24, 24, 48],
                "箱数": [1, 7, 1, 1, 1, 1, 5, 3, 2, 3, 3, 3, 2],
                "箱子毛重（kg）": [12.3, 13.2, 3.8, 13.75, 19.2, 21.29, 11.5, 12.8, 18.6, 10.8, 18.6, 11.3, 18.1],
                "箱子长度（cm）": [29, 38, 30, 29, 38, 42, 45, 46, 46, 46, 46, 46, 46],
                "箱子宽度（cm）": [38, 29, 29.5, 38, 32, 35, 35, 32, 32, 32, 32, 32, 32],
                "箱子高度（cm）": [31, 32, 21, 31, 30, 35, 32, 32, 32, 32, 32, 32, 32],
                "CBM（m³）-箱子": [0.03, 0.04, 0.02, 0.03, 0.04, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05],
                "总重量（kg）-箱子": [12.3, 92.4, 3.8, 13.75, 19.2, 21.29, 57.5, 38.4, 37.2, 32.4, 55.8, 33.9, 36.2],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hz_kongqi.xlsx"
            with pd.ExcelWriter(path) as writer:
                invoice.to_excel(writer, sheet_name="发货单详情", index=False)
                pack.to_excel(writer, sheet_name="装箱信息", index=False)

            processor = PackingBoxProcessor(str(path), str(Path(tmp) / "out.xlsx"))
            result = processor.process()

        lcl_rows = result[result["是否拼箱"] == "拼箱"].copy()
        lcl_rows["计算体积"] = lcl_rows["单箱理论长"] * lcl_rows["单箱理论宽"] * lcl_rows["单箱理论高"]
        self.assertTrue((lcl_rows["计算体积"] <= 50000 + 1e-6).all())
        self.assertEqual(int(result["发货数量"].sum()), int(invoice["发货量"].sum()))

    def test_volume_limit_only_applies_to_hangzhou_groups_with_kongqi(self):
        processor = PackingBoxProcessor("in.xlsx", "out.xlsx")

        # 1) 非杭州虚拟仓但品名含开孔器：不受 50000 体积限制，可合并到同一组
        liangpin_df = pd.DataFrame(
            [
                {"SKU": "A", "发货仓库（单据）": "良品仓", "品名": "开孔器A", "单份总重量": 6000.0, "单份体积": 30000.0},
                {"SKU": "B", "发货仓库（单据）": "良品仓", "品名": "开孔器B", "单份总重量": 6000.0, "单份体积": 30000.0},
            ]
        )
        groups_lp = processor.group_skus_by_weight(liangpin_df, 11500, 18000)
        self.assertEqual(len(groups_lp), 1)

        # 2) 杭州虚拟仓但不含开孔器：不受 50000 体积限制，可合并到同一组
        hz_non_kq_df = pd.DataFrame(
            [
                {"SKU": "C", "发货仓库（单据）": "杭州虚拟仓", "品名": "旋转锉C", "单份总重量": 6000.0, "单份体积": 30000.0},
                {"SKU": "D", "发货仓库（单据）": "杭州虚拟仓", "品名": "旋转锉D", "单份总重量": 6000.0, "单份体积": 30000.0},
            ]
        )
        groups_hz_non_kq = processor.group_skus_by_weight(hz_non_kq_df, 11500, 18000)
        self.assertEqual(len(groups_hz_non_kq), 1)

        # 3) 杭州虚拟仓非开孔器与开孔器混拼后若超过 50000，不允许混进同一组
        hz_mixed_df = pd.DataFrame(
            [
                {"SKU": "E", "发货仓库（单据）": "杭州虚拟仓", "品名": "中心钻E", "单份总重量": 6000.0, "单份体积": 30000.0},
                {"SKU": "F", "发货仓库（单据）": "杭州虚拟仓", "品名": "开孔器F", "单份总重量": 6000.0, "单份体积": 25000.0},
            ]
        )
        groups_hz_mixed = processor.group_skus_by_weight(hz_mixed_df, 11500, 18000)
        self.assertEqual(len(groups_hz_mixed), 2)

    def test_merge_tail_with_non_packing_respects_hangzhou_kongqi_volume(self):
        processor = PackingBoxProcessor("in.xlsx", "out.xlsx")
        tail_sku = {
            "SKU": "KQ_TAIL",
            "发货仓库（单据）": "杭州虚拟仓",
            "品名": "35mm开孔器",
            "发货数量": 25,
            "箱数": 5,
            "单品毛重（g）": 1000.0,
            "箱子毛重（kg）": 5.0,
            "单箱数量": 5,
            "总体积（m³）-箱子": 0.035,
            "单份数量": 5,
            "单份总重量": 5000.0,
            "单份体积": 35000.0,
        }
        groups = [("第1组", [tail_sku], 5000.0)]
        invoice_df = pd.DataFrame(
            [
                {
                    "SKU": "NP_BIG_VOL",
                    "发货仓库（单据）": "杭州虚拟仓",
                    "品名": "大体积配件",
                    "是否拼箱": "不拼箱",
                    "发货数量": 10,
                    "箱数": 5,
                    "单品毛重（g）": 600.0,
                    "箱子毛重（kg）": 1.2,
                    "单箱数量": 2,
                    "总体积（m³）-箱子": 0.005,  # 5箱合计 25000 cm³ -> 35000 + 25000 > 50000
                },
                {
                    "SKU": "NP_FIT",
                    "发货仓库（单据）": "杭州虚拟仓",
                    "品名": "小体积配件",
                    "是否拼箱": "不拼箱",
                    "发货数量": 10,
                    "箱数": 5,
                    "单品毛重（g）": 600.0,
                    "箱子毛重（kg）": 1.2,
                    "单箱数量": 2,
                    "总体积（m³）-箱子": 0.002,  # 5箱合计 10000 cm³ -> 35000 + 10000 <= 50000
                },
            ]
        )

        new_groups, remaining_df = processor.merge_tail_with_non_packing(invoice_df, groups)
        merged_skus = [s["SKU"] for s in new_groups[0][1]]
        self.assertEqual(merged_skus, ["KQ_TAIL", "NP_FIT"])
        self.assertEqual(remaining_df["SKU"].tolist(), ["NP_BIG_VOL"])


def _write_sta_packaging_stub(path: Path, *, sheet_name: str, skus: list[tuple[str, int]], labels: tuple[str, ...]) -> None:
    wb = Workbook()
    wb.active.title = "Instructions"
    ws = wb.create_sheet(sheet_name)
    ws["A3"] = "Total SKUs"
    ws["I3"] = "Total box count:"
    ws["M3"] = 0
    headers = [
        "SKU",
        "Product title ",
        "Id",
        "ASIN",
        "FNSKU",
        "Condition",
        "Prep type",
        "Who preps units?",
        "Who labels units?",
        "Expected quantity",
        "Boxed quantity",
    ]
    for col, header in enumerate(headers, start=1):
        ws.cell(5, col, header)
    for offset, (sku, qty) in enumerate(skus):
        ws.cell(6 + offset, 1, sku)
        ws.cell(6 + offset, 10, qty)
    spec_row = 6 + len(skus) + 1
    for i, label in enumerate(labels):
        ws.cell(spec_row + i, 1, label)
    wb.create_sheet("Metadata")
    wb.save(path)


if __name__ == "__main__":
    unittest.main()
