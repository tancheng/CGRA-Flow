from common.cgra_param import CGRAParam
from common.constants import *


class MultiCGRAParam:
    def __init__(self, rows, cols, globalWidgets=None):
        self.rows = rows
        self.cols = cols
        widgets_ref = globalWidgets if globalWidgets is not None else {}
        self.cgras = [
            [CGRAParam(ROWS, COLS, CONFIG_MEM_SIZE, DATA_MEM_SIZE, widgets_ref) for _ in range(cols)]
            for _ in range(rows)
        ]
        self.selectedCgraParam = None
        self.selected_row = 0
        self.selected_col = 0

    def setSelectedCgra(self, row, col):
        if 0 <= row < self.rows and 0 <= col < self.cols:
            self.selectedCgraParam = self.cgras[row][col]
            self.selected_row = row
            self.selected_col = col
        else:
            raise IndexError(f"Invalid CGRA coordinates: ({row}, {col})")

    def getSelectedCgra(self):
        return self.selectedCgraParam

    def getSelectedCgraId(self):
        return self.selected_row * self.cols + self.selected_col

    def getCgraParam(self, row, col):
        if 0 <= row < self.rows and 0 <= col < self.cols:
            return self.cgras[row][col]
        else:
            raise IndexError(f"Invalid CGRA coordinates: ({row}, {col})")