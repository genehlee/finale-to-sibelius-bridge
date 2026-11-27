import argparse
import gzip
import zipfile
from pathlib import Path

from finale_file_parser.container.musx import MIMETYPE_NAME, MIMETYPE_VALUE, SCORE_NAME
from finale_file_parser.enigma.crypt import decrypt

SAMPLE_ENIGMA_XML = """<?xml version="1.0" encoding="UTF-8"?>
<finale version="27.4" xmlns="http://www.makemusic.com/2012/finale">
  <header>
    <headerData>
      <wordOrder>lo-endian</wordOrder>
    </headerData>
  </header>
  <options>
    <pageFormatOptions>
      <pageFormatScore>
        <pageHeight>3168</pageHeight>
        <pageWidth>2448</pageWidth>
        <pagePercent>100</pagePercent>
        <sysPercent>80</sysPercent>
        <rawStaffHeight>1536</rawStaffHeight>
        <leftPageMarginTop>-144</leftPageMarginTop>
        <leftPageMarginLeft>144</leftPageMarginLeft>
        <leftPageMarginBottom>144</leftPageMarginBottom>
        <leftPageMarginRight>-144</leftPageMarginRight>
      </pageFormatScore>
    </pageFormatOptions>
  </options>
  <others>
    <instUsed cmper="0" inci="0">
      <inst>1</inst>
    </instUsed>
    <staffSpec cmper="1">
      <defaultClef>0</defaultClef>
    </staffSpec>
    <pageSpec cmper="1">
      <height>3168</height>
      <width>2448</width>
      <percent>100</percent>
      <firstSystem>1</firstSystem>
      <margTop>-144</margTop>
      <margLeft>144</margLeft>
      <margBottom>144</margBottom>
      <margRight>-144</margRight>
    </pageSpec>
    <pageSpec cmper="2">
      <height>3168</height>
      <width>2448</width>
      <percent>100</percent>
      <firstSystem>3</firstSystem>
      <margTop>-144</margTop>
      <margLeft>144</margLeft>
      <margBottom>144</margBottom>
      <margRight>-144</margRight>
    </pageSpec>
    <staffSystemSpec cmper="1">
      <startMeas>1</startMeas>
      <endMeas>3</endMeas>
      <ssysPercent>100</ssysPercent>
      <staffHeight>6144</staffHeight>
      <hasStaffScaling/>
    </staffSystemSpec>
    <staffSystemSpec cmper="2">
      <startMeas>3</startMeas>
      <endMeas>5</endMeas>
      <ssysPercent>80</ssysPercent>
      <staffHeight>6144</staffHeight>
    </staffSystemSpec>
    <staffSystemSpec cmper="3">
      <startMeas>5</startMeas>
      <endMeas>7</endMeas>
      <ssysPercent>100</ssysPercent>
      <staffHeight>6144</staffHeight>
    </staffSystemSpec>
    <lockMeas cmper="1">
      <endMeas>3</endMeas>
    </lockMeas>
    <measSpec cmper="1">
      <beats>4</beats>
      <divbeat>1024</divbeat>
    </measSpec>
    <measSpec cmper="2">
      <beats>4</beats>
      <divbeat>1024</divbeat>
    </measSpec>
    <measSpec cmper="3">
      <beats>4</beats>
      <divbeat>1024</divbeat>
      <lineBreak/>
    </measSpec>
    <measSpec cmper="4">
      <beats>4</beats>
      <divbeat>1024</divbeat>
    </measSpec>
    <measSpec cmper="5">
      <beats>4</beats>
      <divbeat>1024</divbeat>
      <pageBreak/>
    </measSpec>
    <measSpec cmper="6">
      <beats>4</beats>
      <divbeat>1024</divbeat>
    </measSpec>
    <frameSpec cmper="1" inci="0">
      <startEntry>1</startEntry>
      <endEntry>4</endEntry>
    </frameSpec>
    <frameSpec cmper="2" inci="0">
      <startEntry>5</startEntry>
      <endEntry>7</endEntry>
    </frameSpec>
    <frameSpec cmper="3" inci="0">
      <startEntry>8</startEntry>
      <endEntry>8</endEntry>
    </frameSpec>
    <markingsCategory cmper="1">
      <categoryType>dynamics</categoryType>
    </markingsCategory>
    <markingsCategory cmper="5">
      <categoryType>techniqueText</categoryType>
    </markingsCategory>
    <markingsCategory cmper="6">
      <categoryType>rehearsalMarks</categoryType>
    </markingsCategory>
    <textExprDef cmper="1">
      <categoryID>1</categoryID>
      <descStr>forte (velocity = 88)</descStr>
      <value>88</value>
    </textExprDef>
    <textExprDef cmper="2">
      <categoryID>5</categoryID>
      <descStr>pizz.</descStr>
    </textExprDef>
    <textExprDef cmper="3">
      <categoryID>6</categoryID>
      <rehearsalMarkStyle>letters</rehearsalMarkStyle>
    </textExprDef>
    <measExprAssign cmper="1" inci="0">
      <textExprID>1</textExprID>
      <horzEvpuOff>24</horzEvpuOff>
      <horzEduOff>1024</horzEduOff>
      <vertOff>-48</vertOff>
      <staffAssign>1</staffAssign>
      <layer>1</layer>
    </measExprAssign>
    <measExprAssign cmper="2" inci="0">
      <textExprID>2</textExprID>
      <horzEvpuOff>12</horzEvpuOff>
      <horzEduOff>0</horzEduOff>
      <vertOff>36</vertOff>
      <staffAssign>1</staffAssign>
    </measExprAssign>
    <measExprAssign cmper="3" inci="0">
      <textExprID>3</textExprID>
      <horzEvpuOff>0</horzEvpuOff>
      <horzEduOff>0</horzEduOff>
      <vertOff>24</vertOff>
      <staffAssign>-1</staffAssign>
    </measExprAssign>
    <measExprAssign cmper="3" inci="1">
      <textExprID>2</textExprID>
      <horzEvpuOff>0</horzEvpuOff>
      <horzEduOff>0</horzEduOff>
      <vertOff>0</vertOff>
      <staffAssign>1</staffAssign>
    </measExprAssign>
    <smartShape cmper="1">
      <shapeType>cresc</shapeType>
      <startTermSeg>
        <endPt>
          <inst>1</inst>
          <meas>1</meas>
          <edu>2048</edu>
        </endPt>
        <endPtAdj>
          <x>24</x>
          <y>-24</y>
          <on/>
        </endPtAdj>
      </startTermSeg>
      <endTermSeg>
        <endPt>
          <inst>1</inst>
          <meas>1</meas>
          <edu>4096</edu>
        </endPt>
      </endTermSeg>
    </smartShape>
    <smartShape cmper="2">
      <shapeType>slurAuto</shapeType>
      <entryBased/>
      <startTermSeg>
        <endPt>
          <inst>1</inst>
          <meas>1</meas>
          <entryNum>2</entryNum>
        </endPt>
        <endPtAdj>
          <x>-12</x>
          <y>24</y>
          <on/>
        </endPtAdj>
      </startTermSeg>
      <endTermSeg>
        <endPt>
          <inst>1</inst>
          <meas>1</meas>
          <entryNum>3</entryNum>
        </endPt>
      </endTermSeg>
    </smartShape>
    <smartShape cmper="3">
      <shapeType>slurUp</shapeType>
      <entryBased/>
      <startTermSeg>
        <endPt>
          <inst>1</inst>
          <meas>1</meas>
          <entryNum>1</entryNum>
        </endPt>
        <endPtAdj>
          <x>100</x>
          <y>100</y>
        </endPtAdj>
      </startTermSeg>
    </smartShape>
  </others>
  <details>
    <staffSize cmper1="1" cmper2="1">
      <staffPercent>50</staffPercent>
    </staffSize>
    <gfhold cmper1="1" cmper2="1">
      <clefID>0</clefID>
      <frame1>1</frame1>
    </gfhold>
    <gfhold cmper1="1" cmper2="2">
      <clefID>0</clefID>
      <frame1>2</frame1>
    </gfhold>
    <gfhold cmper1="1" cmper2="3">
      <clefID>0</clefID>
      <frame1>3</frame1>
    </gfhold>
    <tupletDef entnum="5" inci="0">
      <symbolicNum>3</symbolicNum>
      <symbolicDur>1024</symbolicDur>
      <refNum>2</refNum>
      <refDur>1024</refDur>
      <tupOffX>12</tupOffX>
      <tupOffY>24</tupOffY>
      <brackOffX>0</brackOffX>
      <brackOffY>12</brackOffY>
    </tupletDef>
  </details>
  <entries>
    <entry entnum="1" prev="0" next="2">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>0</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="2" prev="1" next="3">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>1</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="3" prev="2" next="4">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>2</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="4" prev="3" next="0">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>3</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="5" prev="0" next="6">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <tupletStart/>
      <note id="1">
        <harmLev>4</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="6" prev="5" next="7">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>5</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="7" prev="6" next="0">
      <dura>1024</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>6</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
    <entry entnum="8" prev="0" next="0">
      <dura>4096</dura>
      <numNotes>1</numNotes>
      <isValid/>
      <isNote/>
      <note id="1">
        <harmLev>7</harmLev>
        <harmAlt>0</harmAlt>
        <isValid/>
      </note>
    </entry>
  </entries>
  <texts>
    <fileInfo type="title">Synthetic Sample Score</fileInfo>
    <fileInfo type="composer">Test Suite</fileInfo>
    <expression number="1">^fontMus(0,24)f</expression>
    <expression number="2">^fontTxt(1,12)pizz.</expression>
    <expression number="3">^fontTxt(1,14)^rehearsal()</expression>
  </texts>
</finale>
"""


def write_musx_from_xml(enigma_xml: str | bytes, output_path: Path) -> Path:
    xml_bytes = enigma_xml.encode("utf-8") if isinstance(enigma_xml, str) else enigma_xml
    gz_bytes = gzip.compress(xml_bytes)
    encrypted_score = decrypt(gz_bytes)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w") as zf:
        mt_info = zipfile.ZipInfo(MIMETYPE_NAME)
        mt_info.compress_type = zipfile.ZIP_STORED
        mt_info.extra = b""
        zf.writestr(mt_info, MIMETYPE_VALUE)
        zf.writestr(SCORE_NAME, encrypted_score, compress_type=zipfile.ZIP_DEFLATED)
    return output_path


def generate_sample_musx(output_path: Path) -> Path:
    return write_musx_from_xml(SAMPLE_ENIGMA_XML, output_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate a synthetic .musx score for testing")
    parser.add_argument("output", type=Path, nargs="?", default=Path("sample.musx"))
    args = parser.parse_args()
    out = generate_sample_musx(args.output)
    print(str(out.resolve()))
