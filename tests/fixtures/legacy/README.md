# Apache POI legacy fixtures

Unmodified public Apache POI fixtures, downloaded December 6, 2026 from trunk; exact downloaded identity is recorded below. Apache License 2.0; Copyright The Apache Software Foundation.

| File | Source | SHA-256 |
| --- | --- | --- |
| 47304.doc | [source](https://github.com/apache/poi/blob/trunk/test-data/document/47304.doc) | `39170c5a103bb0961b269be04da00ae2ae961da6a26f1624f462ac915adaf13e` |
| 51519.xlsb | [source](https://github.com/apache/poi/blob/trunk/test-data/spreadsheet/51519.xlsb) | `53ebff181db309ae9b602780591836515678db7590aeb59942f9c3348fe61192` |
| basic_test_ppt_file.ppt | [source](https://github.com/apache/poi/blob/trunk/test-data/slideshow/basic_test_ppt_file.ppt) | `e8fd4c38ad72ce3735acbca0b60dd5870fb60f819c169e3947d166f4f1bcc79d` |
| incorrect_slide_order.ppt | [source](https://github.com/apache/poi/blob/trunk/test-data/slideshow/incorrect_slide_order.ppt) | `c9fcede64db56c68d7a2c34667800ee96eae6e4f36a07290c4b47793c7a8bb40` |
| pictures.ppt | [source](https://github.com/apache/poi/blob/trunk/test-data/slideshow/pictures.ppt) | `5318e8486f47c7d9e838eaa4edfe385ba27d7d0ce145364792df53488430e98c` |

Picture placement is independently specified by [Apache POI TestPictures.testReadPictures](https://github.com/apache/poi/blob/trunk/poi-scratchpad/src/test/java/org/apache/poi/hslf/usermodel/TestPictures.java): JPEG on physical slide 1 and PNG on physical slide 2. WMF, EMF and PICT figures in the same fixture are unsupported by AnyDoc 0.2.4; the parser does not claim they were extracted.

`costs.xls` is a synthetic workbook created for OAM. Its only populated cell is D9 on the Costs sheet.
