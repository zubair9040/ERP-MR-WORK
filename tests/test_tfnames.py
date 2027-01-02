import pytest

from erp.tfnames import number_added, number_last


@pytest.mark.parametrize("old,new", [
    ("TF0083 STAPLER MACHINE H/D 23/6 - 23/24 THREE FLOWERS", "STAPLER MACHINE H/D 23/6 - 23/24 THREE FLOWERS TF0083"),
    ("STAPLER MACHINE HEAVY DUTY..TF0084", "STAPLER MACHINE HEAVY DUTY..TF0084"),
    ("TF2308 STAPLER PIN 23/8 THREE FLOWERS (500pcs)", "STAPLER PIN 23/8 THREE FLOWERS (500pcs) TF2308"),
    ("POSTED PAD CUBE 400 SHEETS TF012 THREE FLOWERS", "POSTED PAD CUBE 400 SHEETS THREE FLOWERS TF012"),
    ("TFE3-4 POST IT PAD 3X3 CUT 4 STRIPS", "POST IT PAD 3X3 CUT 4 STRIPS TFE3-4"),
    ("TF0306R STAPLER MACHINE 24/6 ,26/6", "STAPLER MACHINE 24/6 ,26/6 TF0306R"),
    ("TF0015 BINDER CLIP 15MM TF0015", "BINDER CLIP 15MM TF0015"),
    ("SET TF0015 WITH TF0019 CLIP", "SET TF0015 WITH TF0019 CLIP"),
    ("DL0220 STAPLE MACHINE 10NO", "STAPLE MACHINE 10NO DL0220"), ("PIN REMOVER DL-0271 HEAVY DUTY", "PIN REMOVER HEAVY DUTY DL-0271"), ("19MM DL BINDER CLIP", "19MM DL BINDER CLIP"), ("SCISSOR DL-55", "SCISSOR DL-55"), ("TF0015", "TF0015"), ("", ""), (None, "")])
def test_the_tf_number_goes_to_the_end(old, new):
    assert number_last(old) == new
    assert number_last(new) == new          # a second run changes nothing


def test_a_missing_number_is_offered():
    assert number_added("TF0231", "PIN REMOVER THREE FLOWERS 0231") == "PIN REMOVER THREE FLOWERS TF0231"
    assert number_added("TF7103 G", "HIGHLIGHTER (GREEN)") == "HIGHLIGHTER (GREEN) TF7103"
    assert number_added("ERASER (TF)", "ERASER") == "" and number_added("TF225D", "FILE TF255D") == "" and number_added("DL85", "SCISSOR") == ""
