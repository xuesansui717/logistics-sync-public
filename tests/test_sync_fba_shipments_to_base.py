import unittest

import sync_fba_shipments_to_base as sync


class ShipmentDifferenceTests(unittest.TestCase):
    def test_difference_sums_shipped_minus_received(self) -> None:
        row = {
            "shipment_status": "CLOSED",
            "item_list": [
                {"quantity_shipped": 12, "quantity_received": 10},
                {"quantity_shipped": "8", "quantity_received": "8"},
            ],
        }

        self.assertEqual(sync._shipment_difference(row), 2)
        self.assertEqual(sync.build_patch(row)[sync.FIELD_SHIPMENT_DIFFERENCE], 2)

    def test_missing_item_list_does_not_overwrite_existing_difference(self) -> None:
        self.assertIsNone(sync._shipment_difference({}))
        self.assertNotIn(sync.FIELD_SHIPMENT_DIFFERENCE, sync.build_patch({}))

    def test_negative_difference_is_preserved(self) -> None:
        row = {
            "item_list": [
                {"quantity_shipped": 10, "quantity_received": 12},
            ],
        }

        self.assertEqual(sync._shipment_difference(row), -2)


if __name__ == "__main__":
    unittest.main()
