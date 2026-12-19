ai_3ax_post.py - postprocessor FreeCAD CAM (26.3) v stile posta NX_WM 1.ai_3ax (Fanuc, 3 osi)
=====================================================================================

Ustanovka
- Fayl ai_3ax_post.py lezhit v papke makrosov polzovatelya:
  C:\Users\<user>\AppData\Roaming\FreeCAD\v26-3\Macro
  (FreeCAD ishchet tam *_post.py). Kopiya - v E:\FreeCAD_Projects\posts\.
- V GUI: Job -> Post Processor = ai_3ax, zatem knopka "Post process".
  Iz skripta: PostProcessorFactory.get_post_processor(job, "ai_3ax").export()

Chto povtoryaet iz 1.ai_3ax
- % ; (TOOL LIST) ; (Tn - IMYA  G54) ; G91 G28 Z0. ; G91 G28 Y0.0 ; G40 G17 G49 G80
- (OPERATION NAME: ...) ; Tnn M6 (TOOL NAME: ...) ; sleduyushchiy instrument Tnn (prednabor)
- G90 G54 ; G00 X Y ; M1 (tolko posle smeny instrumenta)
- posle smeny: S.. M03, zatem G43 Z.. Hnn M08 ; tot zhe instrument: G43 Z.. Hnn M08, zatem S.. M03
- konec operatsii M09 ; konets programmy: M09 M05 G91 G28 Z0. G91 G28 Y0.0 G49 T<pervyy> M30 %
- format chisel: X/Y/I/J 3 znaka bez lishnikh nuley, Z 4 znaka, F s tochkoy, T/H 2 tsifry,
  G00/G01/G02/G03, bez nomerov kadrov, CRLF, tolko latinitsa (kirillitsa transliteriruetsya)
- tsikly G81/G83 modalno, povtory tolko izmenivshimisya slovami, G80

Ispravleniya (kak v skripte stenka_all.py)
- G0 po X/Y pri tekushchem Z < 1.0 (safe_z) -> G1 F3000
- G0 vniz nizhe Z0 (vkhod rezbofrezy) -> G1 F600

Parametry (Job -> Post Processor Args):
  --ai3-safe-z=1.0  --ai3-rapid-feed=3000  --ai3-plunge-feed=600
  --ai3-fix-rapids=0  --ai3-keep-comments=0  --ai3-preselect=0  --ai3-optional-stop=0
  --ai3-fixture=G54  --ai3-prefix=U1_

Otlichiya / ogranicheniya
- Traektorii - iz FreeCAD, poetomu sami dvizheniya otlichayutsya ot NX; sovpadaet oformlenie.
- G43 Z = vysota Clearance iz FreeCAD (30/40), v NX - svoya vysota.
- G84 (rezbonarezanie metchikom) vyvoditsya kak tsikl bez M29 - kak v 1.ai_3ax (M29 tam net).
- Probnye tsikly NX (probing) ne podderzhivayutsya.
- Post bez POST_TYPE="machine": inache Job bez Machine (legacy) ne pokazyvaet ego v spiske Post Processor.
- Provereno na UST-1 i UST-3 (sm. test\).
