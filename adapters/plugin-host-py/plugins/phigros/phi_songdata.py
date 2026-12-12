"""歌曲静态数据：难度表 + 曲目元数据。

# 原插件的数据来源

`resources/data/` 下 20 个文件（`difficulty.csv` / `info.csv` / `infolist.json` /
`chapters.json` / `illustration.txt` …），由 `update_phidata.ps1` 从社区仓库同步。
`difficulty.csv` 299 行（id + EZ/HD/IN/AT 定数），`info.csv` 299 行（曲名/曲师/画师/
各难度谱师）。

# 这里的做法

**不搬 20 个文件**，只搬两张真正被查询用到的表，**内联成 Python 常量**：

- `DIFFICULTY` —— `{id: {"EZ": 1.0, "HD": 6.5, "IN": 12.6}}`，定数
- `INFO` —— `{id: {"song": ..., "composer": ..., "illustrator": ..., "charter_*": ...}}`

两张表都从原 CSV **逐行转出来**（299 首，与原文件同量），不是抽样。

# 为什么内联而不是读文件

插件目录里多放一个 `.csv` 就多一个「部署时忘了拷」的故障点。数据是**静态的**
（新曲要更新插件版本，与原 `update_phidata.ps1` 的语义一致），内联进 `.py`
让它跟代码同生命周期。

# id 的形状

Phigros 的曲子 id 是 `曲名.曲师`（如 `Glaciaxion.SunsetRay`）。查询时既接受完整
id，也接受「只给曲名」——`find_song()` 会按曲名做前缀/包含匹配。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

#: 四个难度，顺序固定（原插件到处都是这个顺序：EZ < HD < IN < AT）
DIFFICULTIES: tuple[str, ...] = ("EZ", "HD", "IN", "AT")

#: 难度 → 中文名
DIFFICULTY_NAMES: dict[str, str] = {"EZ": "EZ", "HD": "HD", "IN": "IN", "AT": "AT"}

#: 定数表。``None`` 表示该难度不存在。
#: 数据来自原插件 ``resources/data/difficulty.csv``（299 行，逐行转出）。
DIFFICULTY: dict[str, dict[str, float | None]] = {
    "000AinSophAur.Yumeji": {"EZ": 2.5, "HD": 8.4, "IN": 14.4},
    "996.李化禹": {"EZ": 4.0, "HD": 9.4, "IN": 14.7},
    "ABYSSMOTION192333.ariiolTSAR奏Sou": {"EZ": 4.0, "HD": 9.8, "IN": 14.7},
    "ATHAZA.LeaF": {"EZ": 8.6, "HD": 12.9, "IN": 15.7, "AT": 16.6},
    "AbsoluTedisoRdeR.AcuteDisarray": {"EZ": 6.5, "HD": 12.4, "IN": 16.3, "AT": 17.2},
    "Adastraperaspera.RabbitHouse": {"EZ": 6.5, "HD": 12.1, "IN": 16.3},
    "AfterDawn.S9ryne": {"EZ": 3.0, "HD": 10.4, "IN": 15.3},
    "Ajourneytothemoonlight.Yesod": {"EZ": 4.5, "HD": 10.7, "IN": 14.5},
    "Alb.Avans": {"EZ": 3.5, "HD": 8.9, "IN": 14.7},
    "Aleph0.LeaF": {"EZ": 3.5, "HD": 12.2, "IN": 16.0},
    "Aliceinaxxxxxxxx.Nagiha": {"EZ": 5.0, "HD": 9.5, "IN": 15.8},
    "AnotherMe.DAAN": {"EZ": 5.0, "HD": 9.8, "IN": 15.6},
    "AnotherMe.NeutralMoon": {"EZ": 5.5, "HD": 9.3, "IN": 13.6},
    "AnotherRound.JustinDai": {"EZ": 2.5, "HD": 9.6, "IN": 13.3},
    "Antithese.Blacklolita": {"EZ": 4.5, "HD": 10.8, "IN": 15.4, "AT": 16.4},
    "Aphasia.闫东炜": {"EZ": 4.0, "HD": 8.8, "IN": 13.3},
    "AphroditesChildshortver.RUQOA": {"EZ": 3.5, "HD": 8.1, "IN": 13.3},
    "Apocalypse.アリスシャッハと魔法の楽団": {"EZ": 4.0, "HD": 8.6, "IN": 13.5},
    "Apocalyptic.ZClaxxSumaiLight": {"EZ": 3.0, "HD": 10.4, "IN": 13.8},
    "Archidoxen.Se_IRA": {"EZ": 4.0, "HD": 10.0, "IN": 15.6},
    "Ark.kanoryo": {"EZ": 3.5, "HD": 9.5, "IN": 15.0, "AT": 16.5},
    "Arkhei.SeraAmagi": {"EZ": 7.5, "HD": 8.8, "IN": 12.6},
    "ArtificialExistence.JunKuroda": {"EZ": 3.5, "HD": 9.3, "IN": 14.7},
    "AvataarReincarnationofKalpa.ScarletteakaCrYmson": {"EZ": 2.0, "HD": 8.2, "IN": 13.4, "AT": 16.6},
    "Aventyr.GrandThawRigelTheatre": {"EZ": 3.5, "HD": 9.9, "IN": 13.7},
    "BANGINGSTRIKE.DewPleiades": {"EZ": 5.0, "HD": 10.2, "IN": 15.9, "AT": 16.8},
    "BRAINHACKER.SOMON": {"EZ": 4.5, "HD": 9.3, "IN": 14.8},
    "BelieveLightfeat果丸哒呦.ScalerMestie果丸哒呦": {"EZ": 2.5, "HD": 8.9, "IN": 14.6},
    "BetterGraphicAnimation.ルゼ": {"EZ": 6.0, "HD": 11.1, "IN": 15.3},
    "Bitterblossom.imvi": {"EZ": 2.5, "HD": 9.5, "IN": 13.5},
    "Bloom.targ麻团qwq": {"EZ": 3.5, "HD": 11.2, "IN": 14.9},
    "BonusTime.MegaloPaleWhite": {"EZ": 3.5, "HD": 9.5, "IN": 13.8},
    "Bougainvillea.Jade": {"EZ": 4.0, "HD": 8.3, "IN": 13.2},
    "BoundedQuietude.FiniteLimitvsSiLiS": {"EZ": 7.0, "HD": 7.5, "IN": 16.2},
    "BraveNotes.TurquoiseDRIVENota": {"EZ": 5.5, "HD": 11.4, "IN": 14.6},
    "BreakOver.Kforest": {"EZ": 5.0, "HD": 11.5, "IN": 14.1, "AT": 14.9},
    "BreakThroughTheBarrier.lixound": {"EZ": 5.5, "HD": 9.5, "IN": 14.5},
    "BrokenSky.JungoMAX3feat刘佳宜Snow幻影刃shadow": {"EZ": 3.0, "HD": 8.6, "IN": 13.2},
    "Burn.NceS": {"EZ": 7.0, "HD": 11.2, "IN": 15.2},
    "CROSSSOUL.HyuNfeatSyepias": {"EZ": 7.5, "HD": 12.6, "IN": 16.4},
    "Cereris.SunsetRayNceS": {"EZ": 5.5, "HD": 10.9, "IN": 14.7},
    "CervelleConnexion.SCTL": {"EZ": 5.0, "HD": 11.3, "IN": 14.5},
    "Chronologika.Hundotte": {"EZ": 3.5, "HD": 9.8, "IN": 13.9},
    "Chronomia.Lime": {"EZ": 4.5, "HD": 11.1, "IN": 15.4},
    "ChronosCollapseLaCampanella.SunsetRay": {"EZ": 4.5, "HD": 12.5, "IN": 16.3},
    "Chronostasis.黒皇帝": {"EZ": 6.0, "HD": 10.7, "IN": 16.0},
    "Cipher20.TetrajectoryfeatCtymax": {"EZ": 5.0, "HD": 10.3, "IN": 14.4},
    "ClassMemories.AntistarfeatCtymax": {"EZ": 6.0, "HD": 10.8, "IN": 13.8},
    "ClockParadox.WyvernP": {"EZ": 2.0, "HD": 6.0, "IN": 12.5},
    "ColorfulDays.P4koofeatつゆり花鈴": {"EZ": 5.0, "HD": 7.0, "IN": 12.6},
    "CometFeat符白牙.CNHKSS": {"EZ": 3.0, "HD": 10.5, "IN": 13.7},
    "ComputeItWithSomeDevilishAlcoholicSteampunkEngines.かめりあ": {"EZ": 5.5, "HD": 10.6, "IN": 15.8},
    "Concvssion.Halv": {"EZ": 6.0, "HD": 11.3, "IN": 15.6},
    "CraveWave.LandRoot": {"EZ": 2.5, "HD": 8.0, "IN": 13.7},
    "Credits.Frums": {"EZ": 4.5, "HD": 10.4, "IN": 13.6, "AT": 15.7},
    "Cristalisia.onoken": {"EZ": 4.0, "HD": 10.4, "IN": 14.4},
    "CrushBETA.shadow_bling": {"EZ": 4.0, "HD": 10.5, "IN": 15.1},
    "Cthugha.USAO": {"EZ": 6.0, "HD": 10.4, "IN": 16.0, "AT": 16.1},
    "Cuvism.Fl00tvsHalv": {"EZ": 3.0, "HD": 12.2, "IN": 13.9, "AT": 16.7},
    "DESTRUCTION321.Normal1zervsBrokenNerdz": {"EZ": 8.5, "HD": 13.1, "IN": 16.3, "AT": 17.3},
    "DancewithSilence.かめりあ": {"EZ": 7.0, "HD": 10.9, "IN": 15.2},
    "Dash.小红Akane李祥辉": {"EZ": 2.5, "HD": 5.5, "IN": 9.7},
    "DataErr0r.Cosmograph": {"EZ": 6.0, "HD": 11.8, "IN": 14.5},
    "DeadSoul.SoundSouler": {"EZ": 4.5, "HD": 12.3, "IN": 14.4},
    "Demiurge.Rabpit": {"EZ": 1.5, "HD": 7.5, "IN": 11.8},
    "Demonkin.ForgedReigns": {"EZ": 4.5, "HD": 9.2, "IN": 13.8},
    "DerRichter.Ωμεγα": {"EZ": 5.5, "HD": 11.4, "IN": 15.6, "AT": 16.9},
    "DevIAtiOnshortver.polysha": {"EZ": 5.0, "HD": 11.1, "IN": 15.7},
    "Devotion.Connexio": {"EZ": 4.5, "HD": 9.6, "IN": 13.7},
    "DiamondDust.MasahiroGodspeedAoki": {"EZ": 5.0, "HD": 10.8, "IN": 15.3, "AT": 16.7},
    "DiamondEyes.SYNTHETIC": {"EZ": 3.5, "HD": 6.5, "IN": 13.4},
    "Disorder.HyuNfeatYURI": {"EZ": 6.0, "HD": 10.3, "IN": 14.8},
    "DistortedFate.Sakuzyo": {"EZ": 8.1, "HD": 13.5, "IN": 16.3, "AT": 17.4},
    "Dlyrotz.Likey": {"EZ": 4.0, "HD": 9.1, "IN": 13.7},
    "DontNeverAround.HAMA": {"EZ": 5.0, "HD": 11.3, "IN": 15.5},
    "Doppelganger.LeaF": {"EZ": 5.0, "HD": 9.0, "IN": 15.1},
    "Dreamland.z1onkyrrin": {"EZ": 7.0, "HD": 10.3, "IN": 13.6},
    "DropIt.Asuka": {"EZ": 4.0, "HD": 9.2, "IN": 14.2},
    "ENERGYSYNERGYMATRIX.Tanchiky": {"EZ": 5.5, "HD": 11.5, "IN": 14.4},
    "ERABYECONNEC10N.かめりあ": {"EZ": 5.5, "HD": 11.6, "IN": 16.3, "AT": 17.3},
    "ElCondorPasaPhigrosEdit.PlasticFruits": {"EZ": 6.5, "HD": 12.5, "IN": 15.6},
    "Electron.ElousFZ": {"EZ": 3.5, "HD": 9.4, "IN": 13.2},
    "Eltaw.Fl00t": {"EZ": 7.0, "HD": 10.6, "IN": 14.8},
    "Elúltimobaile.Θ": {"EZ": 4.5, "HD": 9.5, "IN": 14.1},
    "EndMe.ZxNXasDelaina": {"EZ": 5.5, "HD": 7.5, "IN": 14.2},
    "EnginexStartmelodymix.CrossingSound": {"EZ": 2.5, "HD": 8.3, "IN": 13.0},
    "EradicationCatastrophe.NceS": {"EZ": 3.5, "HD": 7.5, "IN": 12.7},
    "EternalSnow.AbyssIdols": {"EZ": 4.0, "HD": 9.6, "IN": 13.5},
    "FULiAUTOBUSTER.MYUKKE": {"EZ": 3.5, "HD": 9.7, "IN": 14.6},
    "FULiAUTOSHOOTER.MYUKKE": {"EZ": 3.0, "HD": 9.0, "IN": 14.9},
    "Feast远东之宴.茶鸣拾贰律": {"EZ": 6.5, "HD": 12.1, "IN": 15.5},
    "FinalStep.Lime": {"EZ": 5.5, "HD": 11.0, "IN": 14.1},
    "FindMe.Kforest": {"EZ": 5.5, "HD": 10.5, "IN": 14.3},
    "FixationsTowardtheStars.Foodbot": {"EZ": 3.5, "HD": 10.9, "IN": 14.5},
    "FlutterEcho.Cansol": {"EZ": 3.5, "HD": 9.8, "IN": 14.9},
    "FracturedAngel.DJRaisei": {"EZ": 4.0, "HD": 10.9, "IN": 16.3},
    "FreakyUndulationsNobleKnightsofTune.JehezukielKURORAK": {"EZ": 7.0, "HD": 10.9, "IN": 15.3},
    "FrozenHeart.A39沙包P": {"EZ": 5.0, "HD": 10.6, "IN": 14.6},
    "FutureMind.RayNauticaRekuMochizuki": {"EZ": 4.5, "HD": 11.0, "IN": 14.2},
    "GOODBOUNCE.EBIMAYO": {"EZ": 7.5, "HD": 11.9, "IN": 14.5},
    "GOODFORTUNE.EBIMAYO": {"EZ": 7.5, "HD": 8.7, "IN": 15.7},
    "GOODRAGE.EBIMAYO": {"EZ": 5.0, "HD": 8.5, "IN": 16.0},
    "GOODTEK.EBIMAYO": {"EZ": 5.0, "HD": 10.0, "IN": 14.3},
    "GOODWORLD.EBIMAYO": {"EZ": 3.0, "HD": 11.4, "IN": 14.9},
    "GVNGlitterVomitusandNeon.SaltySaltUnfold33": {"EZ": 5.0, "HD": 9.7, "IN": 15.8},
    "GetBack.CAP3": {"EZ": 6.5, "HD": 10.7, "IN": 14.1},
    "GetReady.iF": {"EZ": 6.0, "HD": 10.7, "IN": 13.8},
    "Glaciaxion.SunsetRay": {"EZ": 1.0, "HD": 6.5, "IN": 12.6},
    "Grimheart.Puru": {"EZ": 3.0, "HD": 8.9, "IN": 13.8},
    "HAZARD.Limpid": {"EZ": 4.5, "HD": 11.0, "IN": 14.8},
    "HardcoreKwaya.EnFr": {"EZ": 4.5, "HD": 8.4, "IN": 14.6},
    "Helios.NOABotaNya": {"EZ": 5.5, "HD": 9.0, "IN": 14.2},
    "HorizonBlue.NothingButRequiemfeatAikapinChiyoko": {"EZ": 6.5, "HD": 11.6, "IN": 15.7},
    "HumaN.SOTUI": {"EZ": 3.0, "HD": 8.0, "IN": 12.9},
    "Hydra.JamesLandinoXAkiraComplex": {"EZ": 6.0, "HD": 11.6, "IN": 15.4, "AT": 17.1},
    "IMustSayNo.TangJuan": {"EZ": 1.5, "HD": 9.2, "IN": 13.5},
    "INFiNiTEENERZYOverdoze.RekuMochizuki": {"EZ": 6.5, "HD": 12.3, "IN": 14.8, "AT": 16.8},
    "Igallta.SeURa": {"EZ": 7.5, "HD": 12.2, "IN": 16.1, "AT": 17.4},
    "Incyde.YbeLL": {"EZ": 6.0, "HD": 12.5, "IN": 16.4},
    "IndelibleScar.Noah": {"EZ": 7.0, "HD": 11.5, "IN": 15.3, "AT": 16.5},
    "InfinityHeaven.HyuN": {"EZ": 3.0, "HD": 8.4, "IN": 13.9},
    "Initialize.iF": {"EZ": 2.5, "HD": 7.0, "IN": 11.6},
    "InvertedWorld.ARForest": {"EZ": 5.5, "HD": 11.2, "IN": 15.5},
    "JourneywithYou.Iris": {"EZ": 5.0, "HD": 10.0, "IN": 13.7},
    "JunXionBetweenLifeAndDeathVIPMix.1N6Fs": {"EZ": 3.0, "HD": 8.7, "IN": 13.4},
    "KIZUNAResolution.TAG": {"EZ": 8.0, "HD": 13.4, "IN": 16.4},
    "KMoeVIP.ZxNX": {"EZ": 3.0, "HD": 8.4, "IN": 15.9},
    "Kerberos.Zris": {"EZ": 5.5, "HD": 12.4, "IN": 15.8},
    "Khalid.Dolphin": {"EZ": 4.0, "HD": 8.2, "IN": 13.1},
    "KhronostasisKatharsis.Halv": {"EZ": 6.0, "HD": 11.8, "IN": 14.0},
    "KirakiraNoelStory.RekuMochizuki": {"EZ": 4.0, "HD": 10.2, "IN": 14.2},
    "Komplexe.雄之助featSennzai": {"EZ": 3.5, "HD": 9.6, "IN": 14.3},
    "LabyrinthinKowloonWalledWorld.かめりあ": {"EZ": 6.0, "HD": 11.4, "IN": 15.6},
    "LeaveAllBehind.rider": {"EZ": 3.0, "HD": 8.9, "IN": 12.7},
    "Letempsperdu.Daison": {"EZ": 4.0, "HD": 9.0, "IN": 12.5},
    "Locomotive.K": {"EZ": 4.0, "HD": 9.7, "IN": 13.5},
    "Luminescence.米虾Fomiki初云CLoudie": {"EZ": 5.5, "HD": 11.0, "IN": 14.5},
    "Luminescent.Daison": {"EZ": 5.5, "HD": 9.7, "IN": 14.4},
    "LuminousEntitiesLostHeart.NormalMfeatUsagiDenki": {"EZ": 5.0, "HD": 10.7, "IN": 15.2},
    "Lyrith迷宮リリス.ユメミド": {"EZ": 5.0, "HD": 11.1, "IN": 16.1, "AT": 16.5},
    "MARENOL.LeaF": {"EZ": 2.0, "HD": 10.3, "IN": 13.9},
    "MOBILYS.Dachs": {"EZ": 5.5, "HD": 9.3, "IN": 14.3},
    "MagentaPotion.EmoCo": {"EZ": 6.5, "HD": 11.3, "IN": 14.4},
    "ManifoldHypothesis.cybermisofeattigerlily": {"EZ": 4.0, "HD": 9.1, "IN": 14.6},
    "MiracleForestVIPMix.Rinthlive": {"EZ": 3.0, "HD": 7.5, "IN": 13.1},
    "NOONEYESMAN.MYUKKE": {"EZ": 7.0, "HD": 10.9, "IN": 15.5},
    "NOx.Juggernaut": {"EZ": 4.5, "HD": 10.3, "IN": 16.1},
    "NYA.FLuoRiTe姜米條": {"EZ": 2.0, "HD": 8.6, "IN": 13.1},
    "NextTime.SaMZIng": {"EZ": 6.0, "HD": 8.7, "IN": 12.4},
    "Nhelv.Silentroom": {"EZ": 1.5, "HD": 12.0, "IN": 15.6},
    "NickofTime.P4koo": {"EZ": 6.0, "HD": 9.3, "IN": 14.7},
    "NightTheater.わかどり": {"EZ": 4.0, "HD": 10.6, "IN": 14.3},
    "NonMelodicRagezMUGEdit.Normal1zer": {"EZ": 5.5, "HD": 11.6, "IN": 16.1},
    "NowIsTheTimeDoIt.RoyMikelate": {"EZ": 4.5, "HD": 11.2, "IN": 14.3},
    "OnAndOn.ETIAfeatJenga": {"EZ": 5.0, "HD": 9.6, "IN": 15.2},
    "Originally.SNKSMizku": {"EZ": 1.0, "HD": 9.3, "IN": 14.5},
    "Orthodox.tokiwa": {"EZ": 4.5, "HD": 8.5, "IN": 13.7},
    "PANICPARADISE.DJSHIONY": {"EZ": 6.5, "HD": 11.5, "IN": 15.4, "AT": 16.5},
    "PRAGMATISMRESURRECTION.Laur": {"EZ": 7.5, "HD": 12.9, "IN": 16.0, "AT": 16.6},
    "PRAW.Bluewind": {"EZ": 6.0, "HD": 10.6, "IN": 15.1},
    "Palescreen.WyvernPfeatMadol": {"EZ": 5.5, "HD": 12.3, "IN": 15.9},
    "ParallelRetrogressionGameVer.Tetrajectory": {"EZ": 7.0, "HD": 10.9, "IN": 14.2},
    "PixelRebelz.Normal1zer": {"EZ": 4.5, "HD": 9.7, "IN": 15.3},
    "PoisonANDORAffection.LeaF": {"EZ": 3.5, "HD": 9.9, "IN": 15.7},
    "Pontdessouvenirs.VeetaCrushvsitsufeatitsu": {"EZ": 5.5, "HD": 10.7, "IN": 15.3},
    "Poseidon.1112vsStar": {"EZ": 6.0, "HD": 8.8, "IN": 12.8, "AT": 16.2},
    "Protoflicker.Silentroom": {"EZ": 3.5, "HD": 9.7, "IN": 15.4},
    "QZKagoRequiem.tpazolite": {"EZ": 7.5, "HD": 13.3, "IN": 16.3, "AT": 17.4},
    "QuantumHyperspace.D_AAN": {"EZ": 6.0, "HD": 11.2, "IN": 15.0},
    "RESSiSTANCE.ぐるたみん": {"EZ": 6.5, "HD": 11.2, "IN": 16.1},
    "RIPPER.Friedwav": {"EZ": 6.5, "HD": 11.7, "IN": 15.4},
    "Radiance.Nhato": {"EZ": 3.5, "HD": 11.9, "IN": 14.0, "AT": 15.6},
    "RainyHeart.BelieverInYou阿卡姆巫师": {"EZ": 4.0, "HD": 9.4, "IN": 12.9},
    "RainySeason.AbyssIdols": {"EZ": 5.5, "HD": 10.7, "IN": 14.2},
    "Ramification.rareguyReina": {"EZ": 5.0, "HD": 10.4, "IN": 14.8},
    "Random.SobremSilentroom": {"EZ": 5.5, "HD": 12.2, "IN": 14.7},
    "ReEndofaDream.umavsモリモリあつし": {"EZ": 7.5, "HD": 13.0, "IN": 15.9, "AT": 16.9},
    "Re_NascencePsystyleVer.Rinth_live": {"EZ": 5.5, "HD": 11.7, "IN": 14.4},
    "Realms.HinkikAHimitsu": {"EZ": 3.5, "HD": 10.2, "IN": 13.8},
    "Rebirth.ああああ": {"EZ": 6.0, "HD": 12.0, "IN": 15.4},
    "Reimei.影虎": {"EZ": 6.5, "HD": 11.7, "IN": 15.1},
    "Resolver.Gomadare": {"EZ": 3.0, "HD": 8.4, "IN": 14.4},
    "Retribution.nmyKryexe": {"EZ": 6.0, "HD": 11.6, "IN": 16.2},
    "RetributionCycleofRedemption.ArdolfvsDaily天利": {"EZ": 6.0, "HD": 11.3, "IN": 16.2},
    "Rrharil.TeamGrimoire": {"EZ": 7.0, "HD": 12.7, "IN": 16.1, "AT": 17.6},
    "RubbishSorting.CtymaxvsNceS": {"EZ": 3.5, "HD": 9.4, "IN": 13.1},
    "SATELLITE.かめりあ": {"EZ": 5.0, "HD": 9.9, "IN": 14.3, "AT": 16.2},
    "SIGMA.Kryexe": {"EZ": 5.0, "HD": 10.5, "IN": 15.8},
    "SURREALISM.Itsuki": {"EZ": 5.0, "HD": 9.4, "IN": 13.4},
    "Schadenfreude.ZxNX": {"EZ": 4.5, "HD": 10.6, "IN": 15.1},
    "SecretIllumination.Yooh": {"EZ": 5.0, "HD": 10.2, "IN": 14.7},
    "Sein.朔Apo11oprogramvsお月さま交響曲ftkuroa荒巻": {"EZ": 5.0, "HD": 10.1, "IN": 15.1},
    "Shadow.SumaiLightvs姜米條": {"EZ": 6.5, "HD": 10.5, "IN": 14.6, "AT": 16.2},
    "Shelter.MeatyRabbitNceS": {"EZ": 3.5, "HD": 8.8, "IN": 13.2},
    "ShineAfter.ADeanJocularACE": {"EZ": 4.0, "HD": 9.7, "IN": 14.6},
    "SilenceisGoldenSpeechisGolden.NIWASHI": {"EZ": 5.0, "HD": 9.3, "IN": 15.6},
    "SnowDesert.WyvernP": {"EZ": 5.0, "HD": 10.3, "IN": 13.4},
    "SolaggyfeatUzumaki.ShrimpCatsはぁち後藤涼輔": {"EZ": 5.0, "HD": 9.5, "IN": 14.6},
    "SparkleNewLife.rider": {"EZ": 4.0, "HD": 9.2, "IN": 12.8},
    "Spasmodic.姜米條颶風元力上人": {"EZ": 8.2, "HD": 13.3, "IN": 15.5, "AT": 16.7},
    "SpeedUp.DarTokki": {"EZ": 4.5, "HD": 10.3, "IN": 14.0},
    "Spotlight.Ardolf": {"EZ": 4.5, "HD": 9.9, "IN": 14.4},
    "StardustRAY.kanonevsBlackY": {"EZ": 6.0, "HD": 12.3, "IN": 16.5, "AT": 17.2},
    "Starduster.Quree": {"EZ": 5.5, "HD": 11.4, "IN": 15.2},
    "Stasis.Maozon": {"EZ": 5.0, "HD": 10.1, "IN": 15.3, "AT": 16.7},
    "SultanRage.MonstDeath": {"EZ": 4.0, "HD": 7.0, "IN": 12.3},
    "SwingSkipDrop.ミハイル": {"EZ": 4.5, "HD": 9.1, "IN": 15.5},
    "TECHNOPOLIS2085.PRASTIKDANCEFLOOR": {"EZ": 5.0, "HD": 10.2, "IN": 14.1, "AT": 15.9},
    "TemporalShifting.LureRabbitVC": {"EZ": 4.0, "HD": 11.5, "IN": 15.2},
    "TheChariotREVIIVAL.Attoclef": {"EZ": 5.0, "HD": 9.0, "IN": 14.0},
    "TheMountainEater.PaulBazooka": {"EZ": 5.5, "HD": 9.6, "IN": 14.8},
    "TheWholeRest.KIVΛ": {"EZ": 5.0, "HD": 9.6, "IN": 13.6},
    "Thrashforce.KAHvsE0ri4": {"EZ": 4.5, "HD": 10.7, "IN": 15.3},
    "TimetoNightSkyfeatLeeYuJin.HyuNKLYDIX": {"EZ": 3.0, "HD": 10.1, "IN": 13.6},
    "Trane.MALVA": {"EZ": 1.5, "HD": 7.0, "IN": 14.2},
    "TriumphRegret.typeMARS": {"EZ": 5.0, "HD": 10.0, "IN": 15.0},
    "Trojan.litmus": {"EZ": 5.5, "HD": 10.8, "IN": 15.0},
    "UnorthodoxThoughts.Joulez": {"EZ": 5.5, "HD": 12.0, "IN": 13.9},
    "Upshift.Iriss-Frantzz": {"EZ": 6.0, "HD": 10.8, "IN": 15.5},
    "WATER.A39沙包P": {"EZ": 4.5, "HD": 9.4, "IN": 13.6},
    "Wavetapper.Frums": {"EZ": 6.0, "HD": 9.4, "IN": 13.9},
    "Wintercube.CtymaxfeatNceS": {"EZ": 3.5, "HD": 8.2, "IN": 13.3},
    "WithYou.Cashew": {"EZ": 3.5, "HD": 9.1, "IN": 13.5},
    "XING.ginkiha": {"EZ": 5.5, "HD": 9.9, "IN": 13.9},
    "Xenolith.Tatsh": {"EZ": 4.0, "HD": 8.5, "IN": 14.2},
    "Xepion.Acotto": {"EZ": 2.5, "HD": 9.8, "IN": 14.8},
    "YouaretheMiserable.tpazolite": {"EZ": 6.0, "HD": 11.7, "IN": 14.1, "AT": 15.8},
    "atruthseekerCommunicationwithUtopiawillbelost.kuro": {"EZ": 6.5, "HD": 12.4, "IN": 15.8},
    "bye.DingerBox": {"EZ": 4.0, "HD": 9.1, "IN": 14.8},
    "cryout.JuE": {"EZ": 3.5, "HD": 9.9, "IN": 13.6},
    "csqn.Aoi": {"EZ": 5.0, "HD": 12.2, "IN": 15.9},
    "dBdoll.YUESTEVENuen": {"EZ": 1.5, "HD": 3.5, "IN": 8.3, "AT": 13.6},
    "energytrixxx.KAH": {"EZ": 5.0, "HD": 10.4, "IN": 15.4},
    "iLArtifact.Link0": {"EZ": 5.5, "HD": 10.5, "IN": 15.7},
    "inferior.姜米條": {"EZ": 7.0, "HD": 7.5, "IN": 14.6},
    "lifeflashesbeforeweebeyes.BilliumMoto": {"EZ": 6.5, "HD": 11.9, "IN": 14.9},
    "mechanted.rareguy": {"EZ": 3.0, "HD": 11.3, "IN": 14.9},
    "microwav.dandeless": {"EZ": 6.0, "HD": 10.5, "IN": 14.7},
    "modulus.PTB10": {"EZ": 4.5, "HD": 10.4, "IN": 14.9},
    "opia.rN": {"EZ": 5.5, "HD": 10.6, "IN": 15.6},
    "parsey.siqlo": {"EZ": 4.0, "HD": 11.7, "IN": 14.6},
    "slips.rintarosoma": {"EZ": 6.0, "HD": 12.8, "IN": 16.0, "AT": 16.8},
    "valorstarcross.LundyvsWyvren": {"EZ": 6.5, "HD": 12.7, "IN": 15.8},
    "volcanic.DETROakaルゼ": {"EZ": 7.5, "HD": 12.1, "IN": 14.7, "AT": 16.6},
    "いざ参ります.Uskefeat棗いつき": {"EZ": 3.5, "HD": 9.2, "IN": 15.0},
    "ぱぴぷぴぷぴぱ.ころねぽちWith立秋": {"EZ": 5.0, "HD": 12.3, "IN": 15.9},
    "もぺもぺ.LeaF": {"EZ": 2.0, "HD": 6.5, "IN": 11.1, "AT": 15.4},
    "アンビバレンス.すりぃ相沢": {"EZ": 4.0, "HD": 8.7, "IN": 14.1},
    "インフェルノシティ.Ponchifeatはぁち": {"EZ": 4.5, "HD": 11.5, "IN": 15.7},
    "インマイマインド.レシオP": {"EZ": 1.5, "HD": 9.2, "IN": 12.2},
    "ジングルベルJingleBell.A39沙包P": {"EZ": 4.5, "HD": 8.5, "IN": 14.5},
    "ストレイソウルアラウンド.みーに": {"EZ": 6.0, "HD": 9.8, "IN": 14.3},
    "ニライカナイNiraicA_naiMix.roopfromSTR": {"EZ": 3.0, "HD": 8.3, "IN": 13.5},
    "万吨匿名信.闫东炜": {"EZ": 4.5, "HD": 9.5, "IN": 13.3},
    "云女孩.符白牙SiYFics": {"EZ": 2.0, "HD": 8.9, "IN": 12.8},
    "今天不是明天.PIKASONICfeat兰音Reine": {"EZ": 2.5, "HD": 8.3, "IN": 13.4},
    "光.姜米條": {"EZ": 2.0, "HD": 7.5, "IN": 12.4},
    "千紫万紅.r0yvsWABI": {"EZ": 4.5, "HD": 12.1, "IN": 15.5},
    "双重间谍DoubleAgent.WAVAV": {"EZ": 4.5, "HD": 11.8, "IN": 15.7},
    "君往何处QuoVadis.M2U": {"EZ": 4.0, "HD": 8.6, "IN": 14.1},
    "大和撫子WildDances.adapatorvsDRIVE": {"EZ": 5.5, "HD": 11.8, "IN": 15.1},
    "宇宙残骸少女CosmicDustyGirl.辻原一郎": {"EZ": 6.0, "HD": 10.2, "IN": 13.7},
    "尊師TheGuru.rider": {"EZ": 6.0, "HD": 11.6, "IN": 15.4},
    "幻影鬼魅PLEASE.R300K": {"EZ": 5.5, "HD": 9.6, "IN": 15.2, "AT": 17.0},
    "幽世桔梗.Capchiifeatまるもこ": {"EZ": 4.5, "HD": 10.1, "IN": 14.8},
    "开心病.闫东炜": {"EZ": 7.0, "HD": 11.9, "IN": 13.8},
    "彩.MisoilePunch": {"EZ": 7.0, "HD": 12.1, "IN": 16.2},
    "彼方へ名もなき海辺より.打打だいず&月乃": {"EZ": 3.5, "HD": 8.1, "IN": 14.5},
    "心の記憶.A39沙包P": {"EZ": 3.5, "HD": 9.1, "IN": 13.3},
    "心之所向.姜米條": {"EZ": 4.0, "HD": 8.2, "IN": 13.8},
    "明鏡烈火.MUEvsRekuMochizuki": {"EZ": 6.0, "HD": 11.1, "IN": 15.9},
    "暗夜苏醒REANIMATE.Warak": {"EZ": 5.0, "HD": 12.8, "IN": 15.3},
    "最高傑作.PYKAMIA": {"EZ": 4.5, "HD": 9.3, "IN": 13.9},
    "月下缭乱.月見静華vsLUNARiUM": {"EZ": 4.5, "HD": 9.4, "IN": 14.9},
    "月詠に鳴る.Feryquitousfeat藍月なくる": {"EZ": 6.0, "HD": 11.4, "IN": 14.5, "AT": 15.7},
    "望影の方舟Six.SeURa": {"EZ": 6.5, "HD": 11.9, "IN": 15.9},
    "桜樹街道.kozatosnow": {"EZ": 3.5, "HD": 8.1, "IN": 13.0},
    "混乱Confusion.OnlyMyBlackScore": {"EZ": 4.0, "HD": 10.0, "IN": 14.8},
    "游园地.椒盐菠萝": {"EZ": 2.5, "HD": 7.5, "IN": 13.2},
    "狂喜蘭舞.LeaF": {"EZ": 7.0, "HD": 11.7, "IN": 14.3, "AT": 16.4},
    "瓷岁.茶鸣拾贰律": {"EZ": 2.0, "HD": 6.5, "IN": 7.0},
    "白と黒のバケモノ.テヅカ": {"EZ": 4.0, "HD": 11.4, "IN": 15.9},
    "百鬼夜行.SaladSavior": {"EZ": 4.5, "HD": 10.1, "IN": 15.8},
    "盏茗.茶鸣拾贰律": {"EZ": 1.5, "HD": 4.5, "IN": 13.4},
    "祈-我ら神祖と共に歩む者なり-.光吉猛修VS穴山大輔VSKaiVS水野健治VS大国奏音": {"EZ": 7.0, "HD": 13.2, "IN": 16.4, "AT": 17.3},
    "神話.PicaM2U": {"EZ": 4.0, "HD": 8.7, "IN": 13.5},
    "聖夜讃歌.A39沙包P": {"EZ": 4.5, "HD": 10.1, "IN": 15.2},
    "華灯爱.闫东炜": {"EZ": 6.0, "HD": 10.6, "IN": 13.7},
    "萤火虫の怨.闫东炜": {"EZ": 4.0, "HD": 9.8, "IN": 13.0},
    "蝎虎天体Lacertid.CreamvsDaily天利": {"EZ": 4.5, "HD": 10.8, "IN": 15.5},
    "贝多芬祝福BeethovenBlessing.Nauts": {"EZ": 4.5, "HD": 10.3, "IN": 15.0},
    "重生.姜米條": {"EZ": 4.5, "HD": 8.8, "IN": 14.3},
    "雪降りメリクリ.A39": {"EZ": 4.5, "HD": 10.8, "IN": 15.4},
    "雪降り雪が降っている.AiSSw夜輪ft結月ゆかり": {"EZ": 1.5, "HD": 7.5, "IN": 12.0, "AT": 14.0},
    "零號車輛.seatrus": {"EZ": 7.5, "HD": 12.1, "IN": 16.2},
    "青丘.BLACK0": {"EZ": 5.5, "HD": 10.5, "IN": 15.5},
    "青芽.茶鸣拾贰律": {"EZ": 5.0, "HD": 10.4, "IN": 15.2},
    "风屿.闫东炜": {"EZ": 5.5, "HD": 9.8, "IN": 14.0, "AT": 15.1},
    "黄金之城GOLDTOWN.Memme": {"EZ": 2.0, "HD": 10.2, "IN": 14.7},
}

#: 曲目元数据。``charters`` 是四个难度的谱师（缺的就是空串）。
#: 数据来自原插件 ``resources/data/info.csv``。
INFO: dict[str, dict[str, Any]] = {
    "000AinSophAur.Yumeji": {
        "song": "000 -Ain Soph Aur-",
        "composer": "Yumeji",
        "illustrator": "NerSAN",
        "charters": {"EZ": "Magazet", "HD": "Magazet", "IN": "啊0哒0咔0哟 & Dilated"},
    },
    "996.李化禹": {
        "song": "996",
        "composer": "李化禹",
        "illustrator": "笔记RE",
        "charters": {"EZ": "RTH", "HD": "Likey", "IN": "Barbarianerman & NerSAN in the ICU"},
    },
    "ABYSSMOTION192333.ariiolTSAR奏Sou": {
        "song": "ABYSS MOTION 192.333",
        "composer": "ariiol & 奏Sou",
        "illustrator": "kkmfd",
        "charters": {"EZ": "ABYSS 543.320", "HD": "ABYSS 543.320", "IN": "MOTION 464.237"},
    },
    "ATHAZA.LeaF": {
        "song": "ATHAZA",
        "composer": "LeaF",
        "illustrator": "御坂果子",
        "charters": {"EZ": "LDAJOY&PLEASANT ^V^ LDA", "HD": "ANGER&SORROW >^< LDA", "IN": "Affection&memories \\\\// Salt & Simon_Axis", "AT": "FORGET :: CLUTTER"},
    },
    "AbsoluTedisoRdeR.AcuteDisarray": {
        "song": "AbsoluTe disoRdeR",
        "composer": "Acute Disarray",
        "illustrator": "Kyuare & Wsx",
        "charters": {"EZ": "Su1fuR", "HD": "騎士 vs. Knight", "IN": "Executor-X", "AT": "Apocalyptic Dissonance"},
    },
    "Adastraperaspera.RabbitHouse": {
        "song": "Ad astra per aspera",
        "composer": "Rabbit House",
        "illustrator": "Lyrebird Ferdinant (青鸟&V17AMax Modified)",
        "charters": {"EZ": "Barbarianerman", "HD": "XMT小咩兔", "IN": "Hara小兔组"},
    },
    "AfterDawn.S9ryne": {
        "song": "After Dawn",
        "composer": "S9ryne",
        "illustrator": "月亮酱",
        "charters": {"EZ": "Barbarianerman", "HD": "NerSAN feat. Pcat", "IN": "BarbariaNerSAN feat. Snorkel"},
    },
    "Ajourneytothemoonlight.Yesod": {
        "song": "A journey to the moonlight",
        "composer": "Yesod",
        "illustrator": "汉堡",
        "charters": {"EZ": "Rikko from「PHIGROS MOON」", "HD": "Rikko from「PHIGROS MOON」", "IN": "Ner & 198 from 「PHIGROS MOON」"},
    },
    "Alb.Avans": {
        "song": "Alb",
        "composer": "Avans",
        "illustrator": "©2026 Rayark Inc. CYTUS II®",
        "charters": {"EZ": "Likey", "HD": "Ary", "IN": "Ary"},
    },
    "Aleph0.LeaF": {
        "song": "Aleph-0",
        "composer": "LeaF",
        "illustrator": "Optie",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "Clutter"},
    },
    "Aliceinaxxxxxxxx.Nagiha": {
        "song": "Alice in a xxxxxxxx",
        "composer": "Nagiha",
        "illustrator": "神居冰绘 feat. 祈莲",
        "charters": {"EZ": "XMT小咩兔", "HD": "XMT小咩兔", "IN": "□MT in a XXXXXXXX"},
    },
    "AnotherMe.DAAN": {
        "song": "Another Me",
        "composer": "D_AAN",
        "illustrator": "ZG",
        "charters": {"EZ": "Pcat", "HD": "Another cat", "IN": "NerSAN vs. Ctymax as \"泥头鱼\""},
    },
    "AnotherMe.NeutralMoon": {
        "song": "Another Me",
        "composer": "Neutral Moon",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "Another M3", "HD": "Another M3", "IN": "NerSAN"},
    },
    "AnotherRound.JustinDai": {
        "song": "Another Round",
        "composer": "Justin Dai",
        "illustrator": "艾是Abby",
        "charters": {"EZ": "阿爽", "HD": "Another Stage", "IN": "TimiTini →\"X\"← 阿爽"},
    },
    "Antithese.Blacklolita": {
        "song": "Antithese",
        "composer": "Blacklolita",
        "illustrator": "釜飯轟々丸 + jht (Design: 祈莲)",
        "charters": {"EZ": "SeveredEntity (BlindForest vs. rN) feat. Δ", "HD": "Δ (M3d1uM vs. Salt)", "IN": "StupiGGy -The Origin-", "AT": "弧光"},
    },
    "Aphasia.闫东炜": {
        "song": "Aphasia",
        "composer": "闫东炜",
        "illustrator": "笔记RE",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "AphroditesChildshortver.RUQOA": {
        "song": "Aphrodite's Child (short ver.)",
        "composer": "RUQOA",
        "illustrator": "cala for Immaculée Sekai",
        "charters": {"EZ": "StupiGGy", "HD": "StupiGGy", "IN": "StrayCat"},
    },
    "Apocalypse.アリスシャッハと魔法の楽団": {
        "song": "Apocalypse",
        "composer": "アリスシャッハと魔法の楽団",
        "illustrator": "Lanota © Noxy Games Inc.",
        "charters": {"EZ": "R.", "HD": "B.", "IN": "Rikko & 198"},
    },
    "Apocalyptic.ZClaxxSumaiLight": {
        "song": "Apocalyptic",
        "composer": "Z ClaxX & SumaiLight",
        "illustrator": "佑木いずみ & Ctymax",
        "charters": {"EZ": "阿爽", "HD": "NerSAN", "IN": "NerSAN vs. 阿爽"},
    },
    "Archidoxen.Se_IRA": {
        "song": "Archidoxen",
        "composer": "Se_IRA",
        "illustrator": "n/a (Ctymax modified)",
        "charters": {"EZ": "Rft.", "HD": "Rft.", "IN": "Rft."},
    },
    "Ark.kanoryo": {
        "song": "Ark",
        "composer": "kanoryo",
        "illustrator": "MOAI WORKS",
        "charters": {"EZ": "TimiTini", "HD": "TimiTini", "IN": "阿爽 eat Ctymax", "AT": "StupiGGy"},
    },
    "Arkhei.SeraAmagi": {
        "song": "-Arkhei-",
        "composer": "Sera Amagi",
        "illustrator": "Hachimitsu☆Boy",
        "charters": {"EZ": "-JKy-", "HD": "-JKy-", "IN": "-JKy-"},
    },
    "ArtificialExistence.JunKuroda": {
        "song": "Artificial Existence",
        "composer": "Jun Kuroda",
        "illustrator": "2AI4wU4",
        "charters": {"EZ": "Salt", "HD": "Salt", "IN": "Salt & _鉄 inspired by 存在証明 [X]"},
    },
    "AvataarReincarnationofKalpa.ScarletteakaCrYmson": {
        "song": "Avataar ~Reincarnation of Kalpa~",
        "composer": "Scarlette a.k.a CrYmson",
        "illustrator": "QueseraGames Co., Ltd.",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "Salt", "AT": "XMT & Salt"},
    },
    "Aventyr.GrandThawRigelTheatre": {
        "song": "Äventyr",
        "composer": "Grand Thaw / Rigël Theatre",
        "illustrator": "Grand Thaw / Rigël Theatre",
        "charters": {"EZ": "Barbarianerman", "HD": "Snorkel", "IN": "Barbarianerman vs. Snorkel"},
    },
    "BANGINGSTRIKE.DewPleiades": {
        "song": "BANGING STRIKE",
        "composer": "Dew Pleiades",
        "illustrator": "Rutumn feat. 汉堡",
        "charters": {"EZ": "adky", "HD": "adky", "IN": "Salt & Uvernight", "AT": "魔王、大咩兔の兄 『大咩免』!!"},
    },
    "BRAINHACKER.SOMON": {
        "song": "BRAIN HACKER",
        "composer": "SOMON",
        "illustrator": "SOMON",
        "charters": {"EZ": "BLACK CTYMAX", "HD": "COLORFUL CTYMAX", "IN": "COLORFUL BLACK GAUSBON"},
    },
    "BelieveLightfeat果丸哒呦.ScalerMestie果丸哒呦": {
        "song": "Believe Light (feat. 果丸哒呦)",
        "composer": "Scaler & Mestie & 果丸哒呦",
        "illustrator": "圆规compasses",
        "charters": {"EZ": "Believe Ctymax", "HD": "Believe TimiTini", "IN": "Believe Ctymax & TimiTini"},
    },
    "BetterGraphicAnimation.ルゼ": {
        "song": "Better Graphic Animation",
        "composer": "ルゼ",
        "illustrator": "A-Zero Project",
        "charters": {"EZ": "NerSAN", "HD": "NerSAN", "IN": "縱連打の信者☆無極"},
    },
    "Bitterblossom.imvi": {
        "song": "Bitterblossom",
        "composer": "imvi",
        "illustrator": "鲸弑",
        "charters": {"EZ": "Su1fuR", "HD": "Barbarianerman", "IN": "百九十八"},
    },
    "Bloom.targ麻团qwq": {
        "song": "Bloom",
        "composer": "targ & 麻团qwq",
        "illustrator": "注射",
        "charters": {"EZ": "Salt & Barbarianerman", "HD": "Salt & Barbarianerman", "IN": "SPΔDE & 倪尔qwq"},
    },
    "BonusTime.MegaloPaleWhite": {
        "song": "Bonus Time",
        "composer": "Megalo_PaleWhite",
        "illustrator": "笔记RE",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "Uvernight fixed by 百九十八"},
    },
    "Bougainvillea.Jade": {
        "song": "Bougainvillea",
        "composer": "Jade",
        "illustrator": "TNiK",
        "charters": {"EZ": "Barbarvillea", "HD": "Barbarvillea", "IN": "Barbarvillea"},
    },
    "BoundedQuietude.FiniteLimitvsSiLiS": {
        "song": "Bounded Quietude",
        "composer": "Finite Limit vs SiLiS",
        "illustrator": "Hiro vs Zeth",
        "charters": {"EZ": "LonelyKnight", "HD": "LonelyKnight", "IN": "孤独な騎士 Against 魔王、大咩兔"},
    },
    "BraveNotes.TurquoiseDRIVENota": {
        "song": "Brave Notes",
        "composer": "Turquoise(DRIVE.+Nota)",
        "illustrator": "林语",
        "charters": {"EZ": "Brave Eaimo", "HD": "Brave Eaimo", "IN": "Brave Eaimo"},
    },
    "BreakOver.Kforest": {
        "song": "Break Over",
        "composer": "K-forest",
        "illustrator": "圆规compasses",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "百九十八 vs. Barbarianerman", "AT": "百九十八"},
    },
    "BreakThroughTheBarrier.lixound": {
        "song": "Break Through The Barrier",
        "composer": "lixound",
        "illustrator": "Xquid",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "百九十八"},
    },
    "BrokenSky.JungoMAX3feat刘佳宜Snow幻影刃shadow": {
        "song": "Broken Sky",
        "composer": "Jungo & MAX 3 feat. 刘佳宜Snow & 幻影刃shadow",
        "illustrator": "午苔veeee~",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "Su1fuR"},
    },
    "Burn.NceS": {
        "song": "Burn",
        "composer": "NceS",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "Ctymatch Girl", "HD": "Burn Full Catcats", "IN": "Burn Full Catcats vs. Ctymatch Girl"},
    },
    "CROSSSOUL.HyuNfeatSyepias": {
        "song": "CROSS†SOUL",
        "composer": "HyuN feat. Syepias",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "無†極", "HD": "無†極 fixed by Rikko", "IN": "無†極"},
    },
    "Cereris.SunsetRayNceS": {
        "song": "Cereris",
        "composer": "SunsetRay/NceS",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "StupiGGy"},
    },
    "CervelleConnexion.SCTL": {
        "song": "Cervelle Connexion",
        "composer": "SCTL",
        "illustrator": "SCTL",
        "charters": {"EZ": "Eastern Ailuropoda Gang", "HD": "Eastern Ailuropoda Gang", "IN": "Eastern Ailuropoda Gang"},
    },
    "Chronologika.Hundotte": {
        "song": "Chronologika",
        "composer": "Hundotte",
        "illustrator": "幽灵星",
        "charters": {"EZ": "TimiTini", "HD": "XMT小咩兔", "IN": "Ctymax vs. Barbarianerman"},
    },
    "Chronomia.Lime": {
        "song": "Chronomia",
        "composer": "Lime",
        "illustrator": "inukoro",
        "charters": {"EZ": "Pcat", "HD": "Rikko", "IN": "時の希 & 百九十八"},
    },
    "ChronosCollapseLaCampanella.SunsetRay": {
        "song": "Chronos Collapse - La Campanella",
        "composer": "SunsetRay",
        "illustrator": "老张",
        "charters": {"EZ": "Pcat『Scatter』", "HD": "阿爽『Destroy』", "IN": "NerSAN vs. 阿爽 『Collapse』"},
    },
    "Chronostasis.黒皇帝": {
        "song": "Chronostasis",
        "composer": "黒皇帝",
        "illustrator": "Sand",
        "charters": {"EZ": "Uvernight", "HD": "Uvernight", "IN": "Gausbon fixed by XMT"},
    },
    "Cipher20.TetrajectoryfeatCtymax": {
        "song": "Cipher : /2&//<|0",
        "composer": "Tetrajectory feat. Ctymax",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "Barbarianerman feat. Gausbon"},
    },
    "ClassMemories.AntistarfeatCtymax": {
        "song": "Class Memories",
        "composer": "Antistar feat. Ctymax",
        "illustrator": "xperz",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "JKy"},
    },
    "ClockParadox.WyvernP": {
        "song": "Clock Paradox",
        "composer": "WyvernP",
        "illustrator": "汉堡",
        "charters": {"EZ": "Barbarianerman vs. Alloces", "HD": "Barbarianerman vs. Alloces", "IN": "Barbarianerman vs. Alloces"},
    },
    "ColorfulDays.P4koofeatつゆり花鈴": {
        "song": "Colorful Days♪",
        "composer": "P4koo feat. つゆり花鈴",
        "illustrator": "Doro-nyong & Ratif",
        "charters": {"EZ": "阿♪爽", "HD": "阿♪爽", "IN": "阿♪爽"},
    },
    "CometFeat符白牙.CNHKSS": {
        "song": "Comet",
        "composer": "CNHKSS feat. 符白牙",
        "illustrator": "小黄鸡叽叽叽叽叽叽修复中",
        "charters": {"EZ": "StaR-1", "HD": "無彩色", "IN": "Likey & Barbarianerman"},
    },
    "ComputeItWithSomeDevilishAlcoholicSteampunkEngines.かめりあ": {
        "song": "Compute It With Some Devilish Alcoholic Steampunk Engines",
        "composer": "かめりあ",
        "illustrator": "山崎团",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "Gausbon vs. XMT小咩兔"},
    },
    "Concvssion.Halv": {
        "song": "Concvssion",
        "composer": "Halv",
        "illustrator": "汉堡",
        "charters": {"EZ": "J.R", "HD": "晨", "IN": "Phigros Charting Team"},
    },
    "CraveWave.LandRoot": {
        "song": "Crave Wave",
        "composer": "LandRoot",
        "illustrator": "笔记RE",
        "charters": {"EZ": "Likey", "HD": "Likey", "IN": "Likey feat. 198"},
    },
    "Credits.Frums": {
        "song": "Credits",
        "composer": "Frums",
        "illustrator": "Ctymax",
        "charters": {"EZ": "Ctymax", "HD": "Ctymax", "IN": "Ctymax", "AT": "_鉄 (Isotope 59)"},
    },
    "Cristalisia.onoken": {
        "song": "Cristalisia",
        "composer": "onoken",
        "illustrator": "©2025 Rayark Inc. CYTUS II®",
        "charters": {"EZ": "Skuwo", "HD": "Skuwo", "IN": "Salt"},
    },
    "CrushBETA.shadow_bling": {
        "song": "Crush BETA",
        "composer": "shadow_bling",
        "illustrator": "笔记RE",
        "charters": {"EZ": "Clutter BETA", "HD": "Crush βETA", "IN": "Timi今天吃神马"},
    },
    "Cthugha.USAO": {
        "song": "Cthugha",
        "composer": "USAO",
        "illustrator": "谷地（青鸟 modified）",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "Gausbon", "AT": "百九十八 feat. NerSAN"},
    },
    "Cuvism.Fl00tvsHalv": {
        "song": "Cuvism³",
        "composer": "Fl00t vs Halv",
        "illustrator": "sikkari",
        "charters": {"EZ": "Rikko", "HD": "Rikko³ [Normal]", "IN": "Rikko", "AT": "JKy vs StrayCat"},
    },
    "DESTRUCTION321.Normal1zervsBrokenNerdz": {
        "song": "DESTRUCTION 3,2,1",
        "composer": "Normal1zer vs. Broken Nerdz",
        "illustrator": "rN",
        "charters": {"EZ": "{Demolition,Devastation,Destruction}", "HD": "{Devastation,Destruction}", "IN": "{Destruction}", "AT": "∅"},
    },
    "DancewithSilence.かめりあ": {
        "song": "Dance with Silence",
        "composer": "かめりあ",
        "illustrator": "林语",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "晨_鉄"},
    },
    "Dash.小红Akane李祥辉": {
        "song": "Dash",
        "composer": "小红Akane，李祥晖",
        "illustrator": "艾是Abby",
        "charters": {"EZ": "阿爽 fixed by Barbarianerman", "HD": "阿爽 fixed by Barbarianerman", "IN": "JKy"},
    },
    "DataErr0r.Cosmograph": {
        "song": "DataErr0r",
        "composer": "Cosmograph",
        "illustrator": "Photonskyto",
        "charters": {"EZ": "[!!12:l<l<ο!!]", "HD": "Rikko", "IN": "TangScend -Err0rederci-"},
    },
    "DeadSoul.SoundSouler": {
        "song": "Dead Soul",
        "composer": "Sound Souler",
        "illustrator": "Photonskyto",
        "charters": {"EZ": "Phigros Charting Team", "HD": "Phigros Charting Team", "IN": "Phigros Charting Team"},
    },
    "Demiurge.Rabpit": {
        "song": "Demiurge",
        "composer": "Rabpit",
        "illustrator": "青鸟",
        "charters": {"EZ": "\"Manufacturer\" ~ Rikko", "HD": "\"Creator\" ~ StupiGGy", "IN": "\"Demiurge\" ~ Dawn"},
    },
    "Demonkin.ForgedReigns": {
        "song": "Demonkin",
        "composer": "Forged Reigns",
        "illustrator": "Jeffery",
        "charters": {"EZ": "Alloces", "HD": "Alloces", "IN": "Sillyp & Alloces"},
    },
    "DerRichter.Ωμεγα": {
        "song": "Der Richter",
        "composer": "Ωμεγα",
        "illustrator": "森灵",
        "charters": {"EZ": "Min(C,t,y)", "HD": "Max(C,t,y)", "IN": "Absolute(6)", "AT": "Concat(Ramification,Richter)"},
    },
    "DevIAtiOnshortver.polysha": {
        "song": "DevIAtiOn (short ver.)",
        "composer": "polysha",
        "illustrator": "cala for Immaculée Sekai",
        "charters": {"EZ": "COC", "HD": "COC", "IN": "Nr3_Official"},
    },
    "Devotion.Connexio": {
        "song": "Devotion",
        "composer": "Connexio",
        "illustrator": "Shimoruchiko",
        "charters": {"EZ": "StupiGGy", "HD": "StupiGGy", "IN": "Salt"},
    },
    "DiamondDust.MasahiroGodspeedAoki": {
        "song": "Diamond Dust",
        "composer": "Masahiro “Godspeed” Aoki",
        "illustrator": "SEGA (V17AMax modified)",
        "charters": {"EZ": "Salt", "HD": "Salt", "IN": "Gausbon", "AT": "StupiGGy"},
    },
    "DiamondEyes.SYNTHETIC": {
        "song": "Diamond Eyes",
        "composer": "SYNTHETIC",
        "illustrator": "彗星 feat. 祈莲",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "Clutter"},
    },
    "Disorder.HyuNfeatYURI": {
        "song": "Disorder",
        "composer": "HyuN feat. YURI",
        "illustrator": "Nabom",
        "charters": {"EZ": "Gausbon", "HD": "Gausbon", "IN": "Gausbon"},
    },
    "DistortedFate.Sakuzyo": {
        "song": "Distorted Fate",
        "composer": "Sakuzyo",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "De Fiance", "HD": "Doubt Ful", "IN": "Divination Fortune", "AT": "unDefined Future"},
    },
    "Dlyrotz.Likey": {
        "song": "Dlyrotz",
        "composer": "Likey",
        "illustrator": "DoublePian",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "XMT小咩兔 vs. Barbarianerman"},
    },
    "DontNeverAround.HAMA": {
        "song": "Don't Never Around",
        "composer": "HAMA",
        "illustrator": "Arahosi",
        "charters": {"EZ": "XMT小咩兔", "HD": "XMT小咩兔", "IN": "XMT小咩兔"},
    },
    "Doppelganger.LeaF": {
        "song": "Doppelganger",
        "composer": "LeaF",
        "illustrator": "海产",
        "charters": {"EZ": "Lumiere", "HD": "Lumiere", "IN": "Gausbon"},
    },
    "Dreamland.z1onkyrrin": {
        "song": "Dreamland",
        "composer": "z1on & kyrrin",
        "illustrator": "海产",
        "charters": {"EZ": "Bear", "HD": "Bear", "IN": "XMT & 198"},
    },
    "DropIt.Asuka": {
        "song": "Drop It",
        "composer": "Asuka",
        "illustrator": "TNiK",
        "charters": {"EZ": "Drop Catcats", "HD": "Drop Catcats", "IN": "NerSAN & 百九十八"},
    },
    "ENERGYSYNERGYMATRIX.Tanchiky": {
        "song": "ENERGY SYNERGY MATRIX",
        "composer": "Tanchiky",
        "illustrator": "Karameru",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "Ctymax vs. 阿爽  fixed by B B M pow"},
    },
    "ERABYECONNEC10N.かめりあ": {
        "song": "+ERABY+E CONNEC+10N",
        "composer": "かめりあ",
        "illustrator": "猫箱Catbox feat. 祈莲",
        "charters": {"EZ": "4B314C3042592B45", "HD": "4D45474142592B45", "IN": "4731474142592B45", "AT": "2B45524142592B45"},
    },
    "ElCondorPasaPhigrosEdit.PlasticFruits": {
        "song": "El Condor Pasa (Phigros Edit)",
        "composer": "Plastic Fruits",
        "illustrator": "青鸟",
        "charters": {"EZ": "TimiTini", "HD": "TimiTini", "IN": "XMT小咩兔"},
    },
    "Electron.ElousFZ": {
        "song": "Electron",
        "composer": "ElousΛ.-FZ",
        "illustrator": "DoublePian",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "Eltaw.Fl00t": {
        "song": "Eltaw",
        "composer": "Fl00t",
        "illustrator": "xperz",
        "charters": {"EZ": "JKy", "HD": "JKy", "IN": "BarbariaNERman vs. JKy"},
    },
    "Elúltimobaile.Θ": {
        "song": "El último baile",
        "composer": "Θ",
        "illustrator": "mology (青鸟&V17AMax Modified)",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "百九十八 feat. Likey"},
    },
    "EndMe.ZxNXasDelaina": {
        "song": "End Me",
        "composer": "ZxNX as \"Delaina\"",
        "illustrator": "何呵",
        "charters": {"EZ": "鲲", "HD": "鲲", "IN": "鲲 fixed by 百九十八"},
    },
    "EnginexStartmelodymix.CrossingSound": {
        "song": "Engine x Start!! (melody mix)",
        "composer": "CrossingSound",
        "illustrator": "赤芽",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "阿爽"},
    },
    "EradicationCatastrophe.NceS": {
        "song": "Eradication Catastrophe",
        "composer": "NceS",
        "illustrator": "海产",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman fixed by Clutter", "IN": "Barbarianerman"},
    },
    "EternalSnow.AbyssIdols": {
        "song": "Eternal Snow",
        "composer": "Abyss Idols",
        "illustrator": "Sak",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "JKy"},
    },
    "FULiAUTOBUSTER.MYUKKE": {
        "song": "FULi AUTO BUSTER",
        "composer": "MYUKKE.",
        "illustrator": "cycats",
        "charters": {"EZ": "M3d1uM & 百九十八", "HD": "M3d1uM & 百九十八", "IN": "百九十八 busting 阿爽"},
    },
    "FULiAUTOSHOOTER.MYUKKE": {
        "song": "FULi AUTO SHOOTER",
        "composer": "MYUKKE.",
        "illustrator": "ViscerA & Psycholine",
        "charters": {"EZ": "Knight", "HD": "Knight", "IN": "AUTO. SHOOTER. fixed by Ctymax"},
    },
    "Feast远东之宴.茶鸣拾贰律": {
        "song": "Feast远东之宴",
        "composer": "茶鸣拾贰律",
        "illustrator": "茶鸣拾贰律",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "Gino"},
    },
    "FinalStep.Lime": {
        "song": "Final Step!",
        "composer": "Lime",
        "illustrator": "谷地（青鸟 modified）",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "Barbarianerman vs. Uvernight"},
    },
    "FindMe.Kforest": {
        "song": "Find_Me",
        "composer": "K-forest",
        "illustrator": "YuKiMuMa",
        "charters": {"EZ": "Find_Ctymax", "HD": "Find_Ctymax", "IN": "Find_Ctymax fixed by 百九十八"},
    },
    "FixationsTowardtheStars.Foodbot": {
        "song": "Fixations Toward the Stars",
        "composer": "Foodbot",
        "illustrator": "AriaL [edited by Stelli]",
        "charters": {"EZ": "Salt", "HD": "OPENING/Level R", "IN": "Salt"},
    },
    "FlutterEcho.Cansol": {
        "song": "Flutter Echo",
        "composer": "Cansol",
        "illustrator": "Taurell",
        "charters": {"EZ": "Rikko", "HD": "|R|I|K|K|O| NORMAL", "IN": "Clutter Echo"},
    },
    "FracturedAngel.DJRaisei": {
        "song": "Fractured Angel",
        "composer": "DJ Raisei",
        "illustrator": "OsuMe65",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "逆天使の悪魔 【Likey】"},
    },
    "FreakyUndulationsNobleKnightsofTune.JehezukielKURORAK": {
        "song": "Freaky Undulations ~Noble Knights of Tune~",
        "composer": "Jehezukiel + KURORAK",
        "illustrator": "PEZZ feat. 祈莲 & CattoHato",
        "charters": {"EZ": "Ner ~Freaky Cat of Charting~", "HD": "ARE YOU JEITIE!!!", "IN": "<= Noblesse Jeitie =>"},
    },
    "FrozenHeart.A39沙包P": {
        "song": "Frozen Heart",
        "composer": "A-39 / 沙包P",
        "illustrator": "山山奇",
        "charters": {"EZ": "SantR", "HD": "SantR", "IN": "Likey & Gausbon"},
    },
    "FutureMind.RayNauticaRekuMochizuki": {
        "song": "Future Mind",
        "composer": "Ray Nautica & Reku Mochizuki",
        "illustrator": "Keiby.comics",
        "charters": {"EZ": "Barbarianerman", "HD": "XMT小咩兔", "IN": "Future BarbarXMT"},
    },
    "GOODBOUNCE.EBIMAYO": {
        "song": "GOODBOUNCE",
        "composer": "EBIMAYO",
        "illustrator": "EBIMAYO",
        "charters": {"EZ": "Gausbounce & 晨", "HD": "Gausbounce", "IN": "Ctymax vs. Gausbounce"},
    },
    "GOODFORTUNE.EBIMAYO": {
        "song": "GOODFORTUNE",
        "composer": "EBIMAYO",
        "illustrator": "Ctymax",
        "charters": {"EZ": "晨", "HD": "晨", "IN": "晨"},
    },
    "GOODRAGE.EBIMAYO": {
        "song": "GOODRAGE",
        "composer": "EBIMAYO",
        "illustrator": "Ctymax feat. EBIMAYO",
        "charters": {"EZ": "阿爽", "HD": "阿爽", "IN": "Ctymax vs. 阿爽"},
    },
    "GOODTEK.EBIMAYO": {
        "song": "GOODTEK",
        "composer": "EBIMAYO",
        "illustrator": "Ctymax feat. EBIMAYO",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "GOODWORLD.EBIMAYO": {
        "song": "GOODWORLD",
        "composer": "EBIMAYO",
        "illustrator": "EBIMAYO",
        "charters": {"EZ": "阿爽", "HD": "StupiGGy", "IN": "StupiGGy vs. 阿爽"},
    },
    "GVNGlitterVomitusandNeon.SaltySaltUnfold33": {
        "song": "G.V.N. (Glitter,Vomitus and Neon)",
        "composer": "Salty Salt & Unfold33",
        "illustrator": "祈莲",
        "charters": {"EZ": "B.B.M.", "HD": "B.B.M.", "IN": "A.S.H."},
    },
    "GetBack.CAP3": {
        "song": "Get Back",
        "composer": "CAP3",
        "illustrator": "TNiK",
        "charters": {"EZ": "JKy", "HD": "JKy", "IN": "JKy"},
    },
    "GetReady.iF": {
        "song": "Get Ready!!",
        "composer": "iF",
        "illustrator": "あおお/A-ZERO, morph",
        "charters": {"EZ": "StupiGGy", "HD": "StupiGGy", "IN": "StupiGGy"},
    },
    "Glaciaxion.SunsetRay": {
        "song": "Glaciaxion",
        "composer": "SunsetRay",
        "illustrator": "艾若拉",
        "charters": {"EZ": "Barbarianerman", "HD": "阿爽 fixed by Clutter", "IN": "Barbarianerman vs. NerSAN"},
    },
    "Grimheart.Puru": {
        "song": "Grimheart",
        "composer": "Puru",
        "illustrator": "临时工 & 倪尔",
        "charters": {"EZ": "SimonAxis", "HD": "SimonAxis", "IN": "WhiteCat."},
    },
    "HAZARD.Limpid": {
        "song": "HAZARD",
        "composer": "Limpid",
        "illustrator": "ZG",
        "charters": {"EZ": "NerSAN", "HD": "NerSAN", "IN": "阿爽"},
    },
    "HardcoreKwaya.EnFr": {
        "song": "Hardcore Kwaya",
        "composer": "EnFr",
        "illustrator": "EnFr",
        "charters": {"EZ": "One skunk (Ctymax) in Africa", "HD": "Hardcore Barbaya", "IN": "Two skunks (Ctymax and 晨) in Africa shouting WAHHHHHH!"},
    },
    "Helios.NOABotaNya": {
        "song": "Helios",
        "composer": "NOA(Cortrix) & BotaNya",
        "illustrator": "Spectro",
        "charters": {"EZ": "jeitie goes outside", "HD": "jeitie touches grass", "IN": "jeitie gets sent to the sun"},
    },
    "HorizonBlue.NothingButRequiemfeatAikapinChiyoko": {
        "song": "Horizon Blue",
        "composer": "Nothing But Requiem feat. Aikapin & Chiyoko",
        "illustrator": "Lanota © Noxy Games Inc.",
        "charters": {"EZ": "Nothing But Uvernight", "HD": "Nothing But Likey", "IN": "Nothing But Ner & Pcat"},
    },
    "HumaN.SOTUI": {
        "song": "HumaN",
        "composer": "SOTUI",
        "illustrator": "CH",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "CN_115+TangScend"},
    },
    "Hydra.JamesLandinoXAkiraComplex": {
        "song": "Hydra",
        "composer": "James Landino X Akira Complex",
        "illustrator": "©2025 Rayark Inc. CYTUS II®",
        "charters": {"EZ": "COC", "HD": "COC", "IN": "Su1fuR", "AT": "[该用户已被禁言]"},
    },
    "IMustSayNo.TangJuan": {
        "song": "I Must Say No",
        "composer": "TangJuan",
        "illustrator": "cycats",
        "charters": {"EZ": "Likey", "HD": "JKy", "IN": "Likey & 百九十八"},
    },
    "INFiNiTEENERZYOverdoze.RekuMochizuki": {
        "song": "INFiNiTE ENERZY -Overdoze-",
        "composer": "Reku Mochizuki",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "while(TangScend<=TangScend);", "HD": "while(TangScend>=TangScend);", "IN": "while(TangScend==TangScend);", "AT": "while(TangScend=TangScend);"},
    },
    "Igallta.SeURa": {
        "song": "Igallta",
        "composer": "Se-U-Ra",
        "illustrator": "Se-U-Ra",
        "charters": {"EZ": "信仰の剣『生』", "HD": "平川の剣『士』", "IN": "夜明の剣『靈』", "AT": "断罪の剣『神』"},
    },
    "Incyde.YbeLL": {
        "song": "Incyde",
        "composer": "YbeLL",
        "illustrator": "©2026 Rayark Inc. CYTUS II®",
        "charters": {"EZ": "【梦之起始】爬爬 vs. 盐", "HD": "E00200", "IN": "Magazet wanders within StR-1"},
    },
    "IndelibleScar.Noah": {
        "song": "Indelible Scar",
        "composer": "Noah",
        "illustrator": "兜",
        "charters": {"EZ": "Clutter & Barbarianerman", "HD": "Salt & Barbarianerman", "IN": "Likey affected by Ancestral Xhronicle", "AT": "上班睡大觉_Sleepyhead"},
    },
    "InfinityHeaven.HyuN": {
        "song": "Infinity Heaven",
        "composer": "HyuN",
        "illustrator": "DoublePian",
        "charters": {"EZ": "晨 vs. 阿爽", "HD": "晨 vs. 阿爽", "IN": "晨 vs. 阿爽"},
    },
    "Initialize.iF": {
        "song": "Initialize",
        "composer": "iF",
        "illustrator": "あおお/A-ZERO, morph",
        "charters": {"EZ": "阿爽", "HD": "NerSAN", "IN": "Arenn Saki vs. NerSAN"},
    },
    "InvertedWorld.ARForest": {
        "song": "Inverted World",
        "composer": "ARForest",
        "illustrator": "Mechari (青鸟 modified)",
        "charters": {"EZ": "Clutter", "HD": "ɹǝʇʇnlƆ", "IN": "ƃuɐnɥs∀ .sʌ uoqsnɐ⅁"},
    },
    "JourneywithYou.Iris": {
        "song": "Journey with You",
        "composer": "Iris",
        "illustrator": "BTKCyber (青鸟 modified)",
        "charters": {"EZ": "jouR.ney with hold", "HD": "jouR.ney to the end【COVERED】", "IN": "Su1fuR -All about YOU & ME-"},
    },
    "JunXionBetweenLifeAndDeathVIPMix.1N6Fs": {
        "song": "JunXion Between Life And Death(VIP Mix)",
        "composer": "1N6Fs",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "鲲&百九十八", "HD": "鲲&百九十八", "IN": "鲲&百九十八"},
    },
    "KIZUNAResolution.TAG": {
        "song": "KIZUNA Resolution",
        "composer": "TAG",
        "illustrator": "Transendium",
        "charters": {"EZ": "Likey underground", "HD": "HD R.esolution", "IN": "Sempiternal Fxxxxxx Resolution!"},
    },
    "KMoeVIP.ZxNX": {
        "song": "K.Moe (VIP)",
        "composer": "ZxNX",
        "illustrator": "BTKCyber (青鸟 modified)",
        "charters": {"EZ": "R:kko (IMD)", "HD": "R:kko (IMD)", "IN": "C.Max (PBM)"},
    },
    "Kerberos.Zris": {
        "song": "Kerberos",
        "composer": "Zris",
        "illustrator": "Eridani",
        "charters": {"EZ": "Alloces", "HD": "NerSAN", "IN": "Snorkel vs. NerSAN"},
    },
    "Khalid.Dolphin": {
        "song": "Khalid",
        "composer": "Dolphin",
        "illustrator": "HAZUQU",
        "charters": {"EZ": "Barbarialid", "HD": "Barbarialid", "IN": "Ner＜Jazz for your soul .)"},
    },
    "KhronostasisKatharsis.Halv": {
        "song": "Khronostasis Katharsis",
        "composer": "Halv",
        "illustrator": "utosao",
        "charters": {"EZ": "XMT小咩兔 & Myna", "HD": "XMT小咩兔 & Myna", "IN": "StupiGGy fixed by 百九十八"},
    },
    "KirakiraNoelStory.RekuMochizuki": {
        "song": "Kirakira Noel Story!!",
        "composer": "Reku Mochizuki",
        "illustrator": "ナナシ",
        "charters": {"EZ": "村头村头 CTY Story!!", "HD": "头鱼头鱼 MAX Story!!", "IN": "N\\erry Xmas 2024"},
    },
    "Komplexe.雄之助featSennzai": {
        "song": "Komplexe",
        "composer": "雄之助 feat. Sennzai",
        "illustrator": "SEGA (祈莲 modified)",
        "charters": {"EZ": "Helabot", "HD": "右果_Ary", "IN": "Likey"},
    },
    "LabyrinthinKowloonWalledWorld.かめりあ": {
        "song": "Labyrinth in Kowloon: Walled World",
        "composer": "かめりあ",
        "illustrator": "鲸弑",
        "charters": {"EZ": "VikingNexus", "HD": "VikingNexus", "IN": "198 in Kowloon"},
    },
    "LeaveAllBehind.rider": {
        "song": "Leave All Behind",
        "composer": "rider",
        "illustrator": "笔记RE",
        "charters": {"EZ": "亚树见希子 & 百九十八", "HD": "亚树见希子 & 百九十八", "IN": "亚树见希子 & 百九十八"},
    },
    "Letempsperdu.Daison": {
        "song": "Le temps perdu",
        "composer": "Daison",
        "illustrator": "子狼",
        "charters": {"EZ": "Salt", "HD": "Salt", "IN": "Likey -For an old friend-"},
    },
    "Locomotive.K": {
        "song": "Locomotive",
        "composer": "♠K",
        "illustrator": "Otaku_宅",
        "charters": {"EZ": "Minibus", "HD": "Motorcoach", "IN": "Monorail"},
    },
    "Luminescence.米虾Fomiki初云CLoudie": {
        "song": "Luminescence",
        "composer": "米虾Fomiki & 初云CLoudie",
        "illustrator": "子狼",
        "charters": {"EZ": "XMT小咩兔", "HD": "XMT小咩兔", "IN": "Pcat & 百九十八"},
    },
    "Luminescent.Daison": {
        "song": "Luminescent",
        "composer": "Daison",
        "illustrator": "鲸弑",
        "charters": {"EZ": "Uvernight", "HD": "Uvernight", "IN": "百九十八"},
    },
    "LuminousEntitiesLostHeart.NormalMfeatUsagiDenki": {
        "song": "Luminous Entities Lost Heart",
        "composer": "NormalM feat. Usagi Denki",
        "illustrator": "Transendium",
        "charters": {"EZ": "1uminous StaR", "HD": "1uminous StaR", "IN": "光る星"},
    },
    "Lyrith迷宮リリス.ユメミド": {
        "song": "Lyrith -迷宮リリス-",
        "composer": "ユメミド",
        "illustrator": "何呵",
        "charters": {"EZ": "Arenn Saki as \"mAze\"", "HD": "Arenn Saki as \"myStery\"", "IN": "XMT as \"eX-MentalisT\"", "AT": "CN_115 as \"prediCameNt\""},
    },
    "MARENOL.LeaF": {
        "song": "MARENOL",
        "composer": "LeaF",
        "illustrator": "喵n葵",
        "charters": {"EZ": "H.C.C. fixed by Barbarinerman", "HD": "H.C.C. fixed by Barbarinerman", "IN": "百九十八"},
    },
    "MOBILYS.Dachs": {
        "song": "MOBILYS",
        "composer": "Dachs",
        "illustrator": "わっふゑ",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "StupiGGy vs. 百九十八 ft. 野从"},
    },
    "MagentaPotion.EmoCo": {
        "song": "Magenta Potion",
        "composer": "EmoCo.",
        "illustrator": "NOISER",
        "charters": {"EZ": "Ctymax vs. 晨", "HD": "Ctymax vs. 晨", "IN": "Ctymax vs. 晨"},
    },
    "ManifoldHypothesis.cybermisofeattigerlily": {
        "song": "Manifold Hypothesis",
        "composer": "cybermiso feat. tigerlily",
        "illustrator": "阿清 (青鸟 modified)",
        "charters": {"EZ": "Likey", "HD": "Likey", "IN": "Gausbon feat. 迟戈&野从"},
    },
    "MiracleForestVIPMix.Rinthlive": {
        "song": "Miracle Forest (VIP Mix)",
        "composer": "Rinth_live",
        "illustrator": "L-sp4",
        "charters": {"EZ": "奇跡の希", "HD": "奇跡の希", "IN": "奇跡の希 feat. 奇跡の従"},
    },
    "NOONEYESMAN.MYUKKE": {
        "song": "NO ONE YES MAN",
        "composer": "MYUKKE.",
        "illustrator": "青鸟",
        "charters": {"EZ": "Ctymax", "HD": "晨", "IN": "晨 vs. Ctymax"},
    },
    "NOx.Juggernaut": {
        "song": "NO x",
        "composer": "Juggernaut.",
        "illustrator": "cala for Immaculée Sekai",
        "charters": {"EZ": "Su1fuR", "HD": "IUIsauce", "IN": "StR-1"},
    },
    "NYA.FLuoRiTe姜米條": {
        "song": "NYA!!! (Phigros ver.)",
        "composer": "FLuoRiTe/姜米條",
        "illustrator": "NEKO&海产",
        "charters": {"EZ": "HCC!!!", "HD": "HCC!!!", "IN": "HCC!!!"},
    },
    "NextTime.SaMZIng": {
        "song": "Next Time",
        "composer": "SaMZIng",
        "illustrator": "叶藤",
        "charters": {"EZ": "Gausbon ~ See you next time ~", "HD": "Gausbon ~ See you next time ~", "IN": "Gausbon ~ See you next time ~"},
    },
    "Nhelv.Silentroom": {
        "song": "Nhelv",
        "composer": "Silentroom",
        "illustrator": "駿",
        "charters": {"EZ": "野从", "HD": "StupiGGy", "IN": "森德雷斯 vs. 百九十八"},
    },
    "NickofTime.P4koo": {
        "song": "Nick of Time",
        "composer": "P4koo",
        "illustrator": "青鸟",
        "charters": {"EZ": "晨 vs. XMT小咩兔", "HD": "晨 vs. XMT小咩兔", "IN": "NerSAN"},
    },
    "NightTheater.わかどり": {
        "song": "NightTheater",
        "composer": "わかどり",
        "illustrator": "青鸟",
        "charters": {"EZ": "StR-1 watches Ctyfilm", "HD": "StR-1 watches Ctyfilm", "IN": "LuminousGausbon"},
    },
    "NonMelodicRagezMUGEdit.Normal1zer": {
        "song": "Non-Melodic Ragez (MUG Edit)",
        "composer": "Normal1zer",
        "illustrator": "cycats",
        "charters": {"EZ": "Clutter", "HD": "Clutter", "IN": "分化者 fixed by Barbarianerman"},
    },
    "NowIsTheTimeDoIt.RoyMikelate": {
        "song": "Now Is The Time, Do It",
        "composer": "Roy Mikelate",
        "illustrator": "青鸟",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "Pat Brick Man Mr.N feat. Ner of Time"},
    },
    "OnAndOn.ETIAfeatJenga": {
        "song": "On And On!!",
        "composer": "ETIA. feat. Jenga",
        "illustrator": "わっふゑ",
        "charters": {"EZ": "Rikko", "HD": "Rikko", "IN": "NerSAN feat. Takanashi Rikko"},
    },
    "Originally.SNKSMizku": {
        "song": "Originally",
        "composer": "SNKS & Mizku",
        "illustrator": "Keiby.comics",
        "charters": {"EZ": "StR-1", "HD": "StR-9", "IN": "StrayCat"},
    },
    "Orthodox.tokiwa": {
        "song": "Orthodox",
        "composer": "tokiwa",
        "illustrator": "cycats",
        "charters": {"EZ": "StR-1", "HD": "StR-1", "IN": "Uvernight fixed by StR-1"},
    },
    "PANICPARADISE.DJSHIONY": {
        "song": "PANIC PARADISE",
        "composer": "DJ SHION.Y",
        "illustrator": "百九十八",
        "charters": {"EZ": "Barianic Baradise", "HD": "Barianic Baradise", "IN": "Su1fuR -FAISEURS DE PANIQUE-", "AT": "StR-1"},
    },
    "PRAGMATISMRESURRECTION.Laur": {
        "song": "PRAGMATISM -RESURRECTION-",
        "composer": "Laur",
        "illustrator": "シエラ (Design: 祈莲)",
        "charters": {"EZ": "完璧 [WARNING: DRAG OVERLOAD]", "HD": "完璧 × 北星", "IN": "-NerSAN & Su1fuR-", "AT": "THE LAST 198"},
    },
    "PRAW.Bluewind": {
        "song": "[PRAW]",
        "composer": "Bluewind",
        "illustrator": "老张",
        "charters": {"EZ": "Likey", "HD": "Likey", "IN": "晨 vs. 阿爽"},
    },
    "Palescreen.WyvernPfeatMadol": {
        "song": "Palescreen",
        "composer": "WyvernP feat. Madol",
        "illustrator": "GAMEBAKA",
        "charters": {"EZ": "Jeitie", "HD": "Jeitie", "IN": "Jeitie"},
    },
    "ParallelRetrogressionGameVer.Tetrajectory": {
        "song": "Parallel Retrogression(Game Ver.)",
        "composer": "Tetrajectory",
        "illustrator": "青鸟",
        "charters": {"EZ": "HaraKuma", "HD": "HaraKuma", "IN": "HaraKuma"},
    },
    "PixelRebelz.Normal1zer": {
        "song": "Pixel Rebelz",
        "composer": "Normal1zer",
        "illustrator": "艾是Abby",
        "charters": {"EZ": "Knight", "HD": "Knight", "IN": "NerSAN"},
    },
    "PoisonANDORAffection.LeaF": {
        "song": "Poison AND÷OR Affection",
        "composer": "LeaF",
        "illustrator": "笔记RE/海产",
        "charters": {"EZ": "R/kko", "HD": "&ikko", "IN": "1÷98"},
    },
    "Pontdessouvenirs.VeetaCrushvsitsufeatitsu": {
        "song": "Pont des souvenirs",
        "composer": "VeetaCrush vs. [itsu(feat.itsu)]",
        "illustrator": "林语",
        "charters": {"EZ": "JKy", "HD": "JKy", "IN": "晨"},
    },
    "Poseidon.1112vsStar": {
        "song": "Ποσειδών",
        "composer": "1112 vs. Star＊",
        "illustrator": "老张",
        "charters": {"EZ": "Jαckψ a.k.a JKy", "HD": "Jαckψ", "IN": "Jαckψ feat. Βαρβαροςαντρας", "AT": "上班摸大鱼 a.k.a. 海洋咩兔"},
    },
    "Protoflicker.Silentroom": {
        "song": "Protoflicker",
        "composer": "Silentroom",
        "illustrator": "Lanota © Noxy Games Inc.",
        "charters": {"EZ": "Barbarianerman & J.R", "HD": "RTH", "IN": "Gausbon"},
    },
    "QZKagoRequiem.tpazolite": {
        "song": "QZKago Requiem",
        "composer": "t+pazolite",
        "illustrator": "SEGA (祈莲 modified)",
        "charters": {"EZ": "-", "HD": "Rikko EXPERT Life:999", "IN": "Gausbon", "AT": "Salt feat. M3ow"},
    },
    "QuantumHyperspace.D_AAN": {
        "song": "Quantum Hyperspace",
        "composer": "D_AAN",
        "illustrator": "sa1t",
        "charters": {"EZ": "Bariantum Hyperianerman", "HD": "Bariantum Hyperianerman", "IN": "IMD_0b0110"},
    },
    "RESSiSTANCE.ぐるたみん": {
        "song": "RESSiSTANCE",
        "composer": "ぐるたみん",
        "illustrator": "LINUS",
        "charters": {"EZ": "其一 呼吸尚存的标志", "HD": "其二 向前迈进的理由", "IN": "其三 我所存在的证明"},
    },
    "RIPPER.Friedwav": {
        "song": "RIPPER",
        "composer": "Friedwav",
        "illustrator": "何呵",
        "charters": {"EZ": "撕裂者『無極』 fixed by 晨", "HD": "撕裂者『無極』 fixed by 晨", "IN": "撕裂者『Alloces vs. Shin』"},
    },
    "Radiance.Nhato": {
        "song": "Radiance",
        "composer": "Nhato",
        "illustrator": "SEGA (V17AMax modified)",
        "charters": {"EZ": "Su1fuR", "HD": "Rikko EXPERT Lv.40", "IN": "XMT小咩兔", "AT": "Яadiance"},
    },
    "RainyHeart.BelieverInYou阿卡姆巫师": {
        "song": "Rainy Heart",
        "composer": "BelieverInYou(阿卡姆巫师)",
        "illustrator": "Sodhelium",
        "charters": {"EZ": "Su1fuR", "HD": "Barbarianerman", "IN": "HaraKuma"},
    },
    "RainySeason.AbyssIdols": {
        "song": "Rainy Season",
        "composer": "Abyss Idols",
        "illustrator": "Robin",
        "charters": {"EZ": "StupiGGy", "HD": "StupiGGy", "IN": "Raiky Season"},
    },
    "Ramification.rareguyReina": {
        "song": "Ramification",
        "composer": "rareguy & Reina",
        "illustrator": "cokeAnut",
        "charters": {"EZ": "inert COC", "HD": "totally ramified COC", "IN": "Simon_Axis•騎士•StR-1"},
    },
    "Random.SobremSilentroom": {
        "song": "Random",
        "composer": "Sobrem × Silentroom",
        "illustrator": "Harkiadel",
        "charters": {"EZ": "Barbarianerman", "HD": "IMD_6", "IN": "_鉄"},
    },
    "ReEndofaDream.umavsモリモリあつし": {
        "song": "Re：End of a Dream",
        "composer": "uma vs. モリモリあつし",
        "illustrator": "masiro vs. adaptor",
        "charters": {"EZ": "Barbarianerman, Overture before the story", "HD": "Barbarianerman, Main theme within the somnium", "IN": "Latency, Finale of the dream", "AT": "XMT, Encore after the end"},
    },
    "Re_NascencePsystyleVer.Rinth_live": {
        "song": "Re_Nascence (Psystyle Ver.)",
        "composer": "Rinth_live",
        "illustrator": "Tsuioku",
        "charters": {"EZ": "NerSAN", "HD": "NerSAN", "IN": "NerSAN & 百九十八"},
    },
    "Realms.HinkikAHimitsu": {
        "song": "Realms",
        "composer": "Hinkik & A Himitsu",
        "illustrator": "圆规compasses",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "NerSAN"},
    },
    "Rebirth.ああああ": {
        "song": "Re：birth",
        "composer": "ああああ",
        "illustrator": "QueseraGames Co., Ltd.",
        "charters": {"EZ": "啊哒咔哟 & 小咩兔 & COC", "HD": "啊哒咔哟 & 小咩兔 & COC", "IN": "Gausbon & StupiGGy"},
    },
    "Reimei.影虎": {
        "song": "Reimei",
        "composer": "影虎。",
        "illustrator": "英英英",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "Resolver.Gomadare": {
        "song": "Resolver",
        "composer": "Gomadare",
        "illustrator": "Transendium",
        "charters": {"EZ": "Salt", "HD": "Salt", "IN": "Clutter vs. Salt"},
    },
    "Retribution.nmyKryexe": {
        "song": "Retribution",
        "composer": "nm-y & Kry.exe",
        "illustrator": "NerSAN",
        "charters": {"EZ": "NerSAN", "HD": "NerSAN", "IN": "Ner as \"SPΔDE\""},
    },
    "RetributionCycleofRedemption.ArdolfvsDaily天利": {
        "song": "Retribution ~ Cycle of Redemption ~",
        "composer": "Ardolf vs. Daily天利",
        "illustrator": "死と花の大祭司(ʌᴉoƨმᴉϝ);;",
        "charters": {"EZ": "StR-1 & 右果_Ary", "HD": "StR-1 & 右果_Ary", "IN": "Simon_Axis vs. Likey [Respect Ner as \"SP∆DE\"]"},
    },
    "Rrharil.TeamGrimoire": {
        "song": "Rrhar'il",
        "composer": "Team Grimoire",
        "illustrator": "犀牛坨动画工坊",
        "charters": {"EZ": "RDRT -p 19:08:31", "HD": "RDRT -p 20:02:21", "IN": "RDRT -p 20:08:31", "AT": "RWND -p 16493:62786:92551"},
    },
    "RubbishSorting.CtymaxvsNceS": {
        "song": "Rubbish Sorting",
        "composer": "Ctymax vs. NceS",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "阿爽 vs. Ctymax -Haose 垃圾-", "HD": "阿爽 vs. Ctymax -Haose 垃圾-", "IN": "阿爽 vs. Ctymax -Haose 垃圾-"},
    },
    "SATELLITE.かめりあ": {
        "song": "S.A.T.E.L.L.I.T.E.",
        "composer": "かめりあ",
        "illustrator": "青鸟",
        "charters": {"EZ": "XMT wishing upon a satellite", "HD": "B.A.R.B.A.R.I.A.N.E.R.M.A.N.", "IN": "L.I.K.E.Y.", "AT": "N.E.R.1.9.8."},
    },
    "SIGMA.Kryexe": {
        "song": "SIGMA",
        "composer": "Kry.exe",
        "illustrator": "塔塔",
        "charters": {"EZ": "Barbarianerman.exe", "HD": "Bσrbσriσnermσn.exe", "IN": "Bσrbσriσn∑rmσn.∑x∑"},
    },
    "SURREALISM.Itsuki": {
        "song": "-SURREALISM-",
        "composer": "Itsuki",
        "illustrator": "喵n葵",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "-StupiGGy- fixed by 晨"},
    },
    "Schadenfreude.ZxNX": {
        "song": "Schadenfreude",
        "composer": "ZxNX",
        "illustrator": "验光蒸鱼",
        "charters": {"EZ": "StuRmwind", "HD": "StuRmfeuer", "IN": "''-1''"},
    },
    "SecretIllumination.Yooh": {
        "song": "Secret Illumination",
        "composer": "Yooh",
        "illustrator": "Juice Black (青鸟 modified)",
        "charters": {"EZ": "Likey", "HD": "迟戈 vs. Likey", "IN": "NerSAN"},
    },
    "Sein.朔Apo11oprogramvsお月さま交響曲ftkuroa荒巻": {
        "song": "Sein",
        "composer": "朔(Apo11o program vs. お月さま交響曲) ft. kuroa*×荒巻",
        "illustrator": "hideo",
        "charters": {"EZ": "A.S.H", "HD": "A.S.H", "IN": "A.S.H&晨"},
    },
    "Shadow.SumaiLightvs姜米條": {
        "song": "Shadow",
        "composer": "姜米條&SumaiLight",
        "illustrator": "御坂果子",
        "charters": {"EZ": "晨", "HD": "晨", "IN": "Sillyp vs. 晨", "AT": "J0(_)I2|\\|3y'5 3|\\||)"},
    },
    "Shelter.MeatyRabbitNceS": {
        "song": "Shelter",
        "composer": "MeatyRabbit & NceS",
        "illustrator": "诡异童话",
        "charters": {"EZ": "Cluttler with ShelteR", "HD": "Cluttler with ShelteR", "IN": "人外侵略地球计划"},
    },
    "ShineAfter.ADeanJocularACE": {
        "song": "Shine After",
        "composer": "ADean & JocularACE",
        "illustrator": "海里狄七 feat. 存艺",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "Salt & Uvernight"},
    },
    "SilenceisGoldenSpeechisGolden.NIWASHI": {
        "song": "Silence is Golden, Speech is Golden",
        "composer": "NIWASHI",
        "illustrator": "Jerry & OsuMe65",
        "charters": {"EZ": "Clutter is coppery，Tumult is coppery", "HD": "XMT is silvery, 小咩兔 is silvery", "IN": "Hara is golden, Kuma is golden"},
    },
    "SnowDesert.WyvernP": {
        "song": "Snow Desert",
        "composer": "WyvernP",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "VikingNexus", "HD": "VikingNexus", "IN": "VikingNexus"},
    },
    "SolaggyfeatUzumaki.ShrimpCatsはぁち後藤涼輔": {
        "song": "So laggy! (feat. Uzumaki)",
        "composer": "ShrimpCats. (はぁち×後藤涼輔)",
        "illustrator": "塩焼とまと",
        "charters": {"EZ": "Salt", "HD": "Salt", "IN": "Salt"},
    },
    "SparkleNewLife.rider": {
        "song": "Sparkle New Life",
        "composer": "rider",
        "illustrator": "1B",
        "charters": {"EZ": "Sparkle Ctymax", "HD": "Sparkle Ctymax", "IN": "Sparkle Ctymax fixed by 百九十八"},
    },
    "Spasmodic.姜米條颶風元力上人": {
        "song": "Spasmodic",
        "composer": "姜米條☆颶風 ~ ♫元力上人♫",
        "illustrator": "昔璃☆暴雨 ~ ♫危難聖帝♫",
        "charters": {"EZ": "無極☆雷鳴 ~ ♫死の序曲♫", "HD": "無極☆雷鳴 ~ ♫死の序曲♫", "IN": "無極☆雷鳴 ~ ♫死の序曲♫", "AT": "無極☆雷鳴 ~ ♫死の序曲♫"},
    },
    "SpeedUp.DarTokki": {
        "song": "Speed Up!",
        "composer": "DarTokki",
        "illustrator": "TNiK",
        "charters": {"EZ": "Ctymax vs. 百九十八", "HD": "Ctymax vs. 百九十八", "IN": "Ctymax vs. 百九十八"},
    },
    "Spotlight.Ardolf": {
        "song": "Spotlight",
        "composer": "Ardolf",
        "illustrator": "NerSAN",
        "charters": {"EZ": "Debut under spotlights!< Simon_Axis", "HD": "Simon_Axis >< Likey", "IN": "Likey >IT'S SHOWTIME!"},
    },
    "StardustRAY.kanonevsBlackY": {
        "song": "Stardust:RAY",
        "composer": "kanone vs. BlackY",
        "illustrator": "SEGA (V17AMax modified)",
        "charters": {"EZ": "Simon_Axis vs. Su1fuR", "HD": "Su1fuR vs. Simon_Axis", "IN": "曦枢 vs. 鎏光 -Lv.70 LEAF-", "AT": "完璧 vs. 癒株 -Autumn Memory-"},
    },
    "Starduster.Quree": {
        "song": "Starduster",
        "composer": "Quree",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "NerSAN", "HD": "NerSAN", "IN": "NerSAN"},
    },
    "Stasis.Maozon": {
        "song": "Stasis",
        "composer": "Maozon",
        "illustrator": "Lanota © Noxy Games Inc.",
        "charters": {"EZ": "空の希", "HD": "空の希", "IN": "ST AS is XMT", "AT": "百九十八"},
    },
    "SultanRage.MonstDeath": {
        "song": "Sultan Rage",
        "composer": "MonstDeath",
        "illustrator": "笔记RE",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "SwingSkipDrop.ミハイル": {
        "song": "Swing Skip Drop",
        "composer": "ミハイル",
        "illustrator": "ディン",
        "charters": {"EZ": "Helabot", "HD": "Helabot", "IN": "Swing Salt ♪"},
    },
    "TECHNOPOLIS2085.PRASTIKDANCEFLOOR": {
        "song": "TECHNOPOLIS 2085",
        "composer": "PRASTIK DANCEFLOOR",
        "illustrator": "SEGA (V17AMax modified)",
        "charters": {"EZ": "dancing\"L\"ine 2085", "HD": "迟戈 vs. Likey", "IN": "CTYMAX ????", "AT": "TECHNOXMT vs. LATENCYPOLIS"},
    },
    "TemporalShifting.LureRabbitVC": {
        "song": "Temporal Shifting",
        "composer": "Lure Rabbit & V!C",
        "illustrator": "mology (青鸟&V17AMax Modified)",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "Gausbon vs. 阿爽"},
    },
    "TheChariotREVIIVAL.Attoclef": {
        "song": "The Chariot ~REVIIVAL~",
        "composer": "Attoclef",
        "illustrator": "翠冷兮",
        "charters": {"EZ": "M3d1uM", "HD": "Alloces", "IN": "Ctymax drives in BlindForest"},
    },
    "TheMountainEater.PaulBazooka": {
        "song": "The Mountain Eater",
        "composer": "Paul Bazooka",
        "illustrator": "START SEED",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "TheWholeRest.KIVΛ": {
        "song": "The Whole Rest",
        "composer": "KIVΛ",
        "illustrator": "©2025 Rayark Inc. CYTUS II®",
        "charters": {"EZ": "Salt", "HD": "¯EASY", "IN": "Uvernight from CYTUS II"},
    },
    "Thrashforce.KAHvsE0ri4": {
        "song": "Thrash force",
        "composer": "KAH vs. E0ri4",
        "illustrator": "自動車 原付 vs. GAMEBAKA",
        "charters": {"EZ": "thrAsh forSe", "HD": "thrAsh forSe", "IN": "Uvernight & Su1fuR"},
    },
    "TimetoNightSkyfeatLeeYuJin.HyuNKLYDIX": {
        "song": "Time to Night Sky (feat. Lee Yu Jin)",
        "composer": "HyuN & KLYDIX",
        "illustrator": "ZG",
        "charters": {"EZ": "Rikko", "HD": "Barbarianerman", "IN": "Likey & 198ar"},
    },
    "Trane.MALVA": {
        "song": "Träne",
        "composer": "MALVA.",
        "illustrator": "しえろ",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "Barbarianerman"},
    },
    "TriumphRegret.typeMARS": {
        "song": "Triumph & Regret",
        "composer": "typeMARS",
        "illustrator": "何呵",
        "charters": {"EZ": "Barbarianerman & Regret", "HD": "Barbarianerman & Regret", "IN": "TimiTini & HaraKuma"},
    },
    "Trojan.litmus": {
        "song": "Trojan",
        "composer": "litmus*",
        "illustrator": "Lapelristar (青鸟&V17AMax Modified)",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "Warning: XMT is infected by Trojan!!"},
    },
    "UnorthodoxThoughts.Joulez": {
        "song": "Unorthodox Thoughts",
        "composer": "Joulez",
        "illustrator": "ASXX",
        "charters": {"EZ": "Barbarianerman", "HD": "HaraKuma", "IN": "Barbarianerman vs. HaraKuma"},
    },
    "Upshift.Iriss-Frantzz": {
        "song": "Upshift",
        "composer": "Iriss-Frantzz",
        "illustrator": "Iriss=Frantzz=s-don",
        "charters": {"EZ": "Lumiere", "HD": "CorruptedEntity & 野从", "IN": "_鉄"},
    },
    "WATER.A39沙包P": {
        "song": "WATER",
        "composer": "A-39/沙包P",
        "illustrator": "knife美工刀",
        "charters": {"EZ": "急流に巻き込まれ", "HD": "対流に巻き込まれ", "IN": "乱流に巻き込まれ"},
    },
    "Wavetapper.Frums": {
        "song": "Wavetapper",
        "composer": "Frums",
        "illustrator": "百九十八",
        "charters": {"EZ": "Sillyp", "HD": "Sillyp", "IN": "百九十八 vs. Barbarianerman"},
    },
    "Wintercube.CtymaxfeatNceS": {
        "song": "Winter ↑cube↓",
        "composer": "Ctymax feat. NceS",
        "illustrator": "翠冷兮",
        "charters": {"EZ": "Ctymax after 7 years", "HD": "Salt", "IN": "百九十八"},
    },
    "WithYou.Cashew": {
        "song": "With You",
        "composer": "Cashew",
        "illustrator": "ADZUKI",
        "charters": {"EZ": "with U", "HD": "with U", "IN": "with U"},
    },
    "XING.ginkiha": {
        "song": "XING",
        "composer": "ginkiha",
        "illustrator": "打雷打人（青鸟 modified）",
        "charters": {"EZ": "StupiGGy", "HD": "StupiGGy", "IN": "Sillyp vs. 阿爽"},
    },
    "Xenolith.Tatsh": {
        "song": "Xenolith",
        "composer": "Tatsh",
        "illustrator": "2AI4wU4",
        "charters": {"EZ": "RXhuang", "HD": "RXhuang", "IN": "Xlutter guided by three Oaths"},
    },
    "Xepion.Acotto": {
        "song": "Xep+ion",
        "composer": "Acotto",
        "illustrator": "クルス (Ctymax modified)",
        "charters": {"EZ": "Su1fuR", "HD": "professional Rikko", "IN": "Su1fuRikko"},
    },
    "YouaretheMiserable.tpazolite": {
        "song": "You are the Miserable",
        "composer": "t+pazolite",
        "illustrator": "Lanota © Noxy Games Inc.",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "We are the Miserable", "AT": "Pat Brick Man Mr.C & Mr.B"},
    },
    "atruthseekerCommunicationwithUtopiawillbelost.kuro": {
        "song": "a truth seeker -Communication with Utopia will be lost-",
        "composer": "kuro",
        "illustrator": "rokopon",
        "charters": {"EZ": "上班睡大觉_Sleepyhead", "HD": "上班睡大觉_Sleepyhead", "IN": "-Seek A Lnside Truth-"},
    },
    "bye.DingerBox": {
        "song": "bye",
        "composer": "DingerBox",
        "illustrator": "海产",
        "charters": {"EZ": "Likey", "HD": "Likey", "IN": "Ner ~ See you next time ~"},
    },
    "cryout.JuE": {
        "song": "cryout",
        "composer": "Ju_E",
        "illustrator": "Haight",
        "charters": {"EZ": "Ctymax", "HD": "Ctymax", "IN": "Ctymax but 5 years later"},
    },
    "csqn.Aoi": {
        "song": "c.s.q.n.",
        "composer": "Aoi",
        "illustrator": "Ctymax vs. TNiK feat. 出前",
        "charters": {"EZ": "b.b.n.m.", "HD": "h.o.m.e.e.e.", "IN": "s.t.p.g."},
    },
    "dBdoll.YUESTEVENuen": {
        "song": "dB doll",
        "composer": "YUE.STEVEN/uen",
        "illustrator": "何呵",
        "charters": {"EZ": "阿爽 fixed by Barbarianerman", "HD": "阿爽 fixed by Barbarianerman", "IN": "阿爽", "AT": "NerSAN & 百九十八"},
    },
    "energytrixxx.KAH": {
        "song": "energy trixxx",
        "composer": "KAH",
        "illustrator": "手鞠鈴 & 自動車 原付",
        "charters": {"EZ": "NerSAN", "HD": "NerSANN", "IN": "NerSANNN"},
    },
    "iLArtifact.Link0": {
        "song": "iL-Artifact",
        "composer": "Link''0",
        "illustrator": "Fl00t",
        "charters": {"EZ": "IUIsauce", "HD": "IUIsauce", "IN": "XMT小咩兔 vs. 上班睡大觉_Sleepyhead"},
    },
    "inferior.姜米條": {
        "song": "inferior",
        "composer": "姜米條",
        "illustrator": "群青kurara",
        "charters": {"EZ": "Ner, the inferior", "HD": "Ner, the inferior", "IN": "JKy, the inferior"},
    },
    "lifeflashesbeforeweebeyes.BilliumMoto": {
        "song": "life flashes before weeb eyes",
        "composer": "BilliumMoto",
        "illustrator": "百九十八",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "mechanted.rareguy": {
        "song": "mechanted",
        "composer": "rareguy",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "Ctymax", "HD": "Ctymax", "IN": "Ctymax"},
    },
    "microwav.dandeless": {
        "song": "micro.wav",
        "composer": "dandeless",
        "illustrator": "snake.ribs",
        "charters": {"EZ": "百九十八", "HD": "百九十八", "IN": "百九十八"},
    },
    "modulus.PTB10": {
        "song": "modulus",
        "composer": "PTB10",
        "illustrator": "geralt",
        "charters": {"EZ": "Cty moyules", "HD": "Cty moyules", "IN": "Pat Brick Man Mr.C"},
    },
    "opia.rN": {
        "song": "opia",
        "composer": "rN",
        "illustrator": "rN @ 湯元画伯",
        "charters": {"EZ": "BlindForest", "HD": "BlindForest 『Observing』", "IN": "Jeitie & CorruptedEntity 『Hollow』"},
    },
    "parsey.siqlo": {
        "song": "ρars/ey",
        "composer": "siqlo",
        "illustrator": "出前 x nekomiya",
        "charters": {"EZ": "Rikko", "HD": "Rikko & TangScend", "IN": "TangScend"},
    },
    "slips.rintarosoma": {
        "song": "sølips",
        "composer": "rintaro soma",
        "illustrator": "SEGA (祈莲 modified)",
        "charters": {"EZ": "Helabot", "HD": "Salt", "IN": "St2.1GHz -Før The Pigeons-", "AT": "ø"},
    },
    "valorstarcross.LundyvsWyvren": {
        "song": "valor/starcross",
        "composer": "Lundy vs. Wyvren",
        "illustrator": "AriaL & 57_dayo [edited by Stelli]",
        "charters": {"EZ": "vacant/stupiggy", "HD": "vacant/stupiggy", "IN": "vesper/straycat"},
    },
    "volcanic.DETROakaルゼ": {
        "song": "volcanic",
        "composer": "DETRO a.k.a. ルゼ",
        "illustrator": "あおお/A-ZERO, morph",
        "charters": {"EZ": "Barbarianerman", "HD": "Rikko", "IN": "Ctymax in a volcano, very delicious", "AT": "Alloces"},
    },
    "いざ参ります.Uskefeat棗いつき": {
        "song": "いざ、参ります",
        "composer": "U-ske feat. 棗いつき",
        "illustrator": "緑風マルト",
        "charters": {"EZ": "Clutter & Barbarianerman", "HD": "Clutter & Barbarianerman", "IN": "小咩兔、参上"},
    },
    "ぱぴぷぴぷぴぱ.ころねぽちWith立秋": {
        "song": "ぱぴぷぴぷぴぱ",
        "composer": "ころねぽち With 立秋",
        "illustrator": "上倉エク",
        "charters": {"EZ": "ParParianerman", "HD": "ParParianerman", "IN": "さるふるふるさ"},
    },
    "もぺもぺ.LeaF": {
        "song": "もぺもぺ",
        "composer": "LeaF",
        "illustrator": "cycat",
        "charters": {"EZ": "阿爽 fixed by Barbarinerman", "HD": "阿爽 fixed by Barbarinerman", "IN": "阿爽", "AT": "阿爽"},
    },
    "アンビバレンス.すりぃ相沢": {
        "song": "アンビバレンス",
        "composer": "すりぃ×相沢",
        "illustrator": "SEGA (祈莲 modified)",
        "charters": {"EZ": "XMT小咩兔", "HD": "XMT小咩兔", "IN": "弧光 With Opposition"},
    },
    "インフェルノシティ.Ponchifeatはぁち": {
        "song": "インフェルノシティ",
        "composer": "Ponchi♪ feat. はぁち",
        "illustrator": "LESYEF & 藍瀬 まなみ",
        "charters": {"EZ": "Su1fuR", "HD": "Alloces feat. Uvernight", "IN": "Alloces"},
    },
    "インマイマインド.レシオP": {
        "song": "インマイマインド",
        "composer": "レシオP",
        "illustrator": "すずか爆弾",
        "charters": {"EZ": "Salt", "HD": "Salt", "IN": "ネルサン (I make charts slowly)"},
    },
    "ジングルベルJingleBell.A39沙包P": {
        "song": "ジングルベル(Jingle Bell)",
        "composer": "A-39/沙包P",
        "illustrator": "爱39的Konya",
        "charters": {"EZ": "merry CNrisTimas", "HD": "merry XM AS", "IN": "NerSANTA vs. BarbarianerSLEDGE"},
    },
    "ストレイソウルアラウンド.みーに": {
        "song": "ストレイソウル・アラウンド",
        "composer": "みーに",
        "illustrator": "伊恩 (青鸟 modified)",
        "charters": {"EZ": "JKy as \"Stray Cat\"", "HD": "Stray Cat Around", "IN": "クラッタ・アナザー・ラウンド"},
    },
    "ニライカナイNiraicA_naiMix.roopfromSTR": {
        "song": "ニライカナイ (NiraicA_nai Mix)",
        "composer": "roop from STR",
        "illustrator": "3z",
        "charters": {"EZ": "Barbarianerman", "HD": "Ctymax respect for STAR TRACK in 2008", "IN": "Ctymax respect for STAR TRACK in 2008"},
    },
    "万吨匿名信.闫东炜": {
        "song": "万吨匿名信",
        "composer": "闫东炜",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "猫の信 & 百九十八", "HD": "猫の信 & 百九十八", "IN": "猫の信 & 百九十八"},
    },
    "云女孩.符白牙SiYFics": {
        "song": "云女孩",
        "composer": "符白牙/SiYFics",
        "illustrator": "御坂果子",
        "charters": {"EZ": "Cloud Catcats", "HD": "Cloud Catcats", "IN": "云正太"},
    },
    "今天不是明天.PIKASONICfeat兰音Reine": {
        "song": "今天不是明天",
        "composer": "PIKASONIC feat. 兰音Reine",
        "illustrator": "KiTA & 一击即溃",
        "charters": {"EZ": "扫佛不是嫂夫", "HD": "扫佛不是嫂夫", "IN": "杂波不是杂啵，野从不是野丛"},
    },
    "光.姜米條": {
        "song": "光",
        "composer": "姜米條",
        "illustrator": "winder",
        "charters": {"EZ": "Catcats & 百九十八 fixed by Clutter", "HD": "Catcats & 百九十八 fixed by Clutter", "IN": "Catcats & 百九十八"},
    },
    "千紫万紅.r0yvsWABI": {
        "song": "千紫万紅",
        "composer": "r0y vs. WABI",
        "illustrator": "中本ひょうり",
        "charters": {"EZ": "Rikko", "HD": "実戦 with Rikko", "IN": "Salt & Barbarianerman"},
    },
    "双重间谍DoubleAgent.WAVAV": {
        "song": "双重间谍 (Double Agent)",
        "composer": "Wav.AV",
        "illustrator": "RM Design Team (青鸟 modified)",
        "charters": {"EZ": "穿山甲-1", "HD": "StupiGGy", "IN": "Spy-Simon_Axis | Spy-騎士"},
    },
    "君往何处QuoVadis.M2U": {
        "song": "君往何处 (Quo Vadis)",
        "composer": "M2U",
        "illustrator": "LRAY (青鸟 modified)",
        "charters": {"EZ": "Where are Ctymax and 阿爽?", "HD": "Where are Ctymax and 阿爽?", "IN": "Salt"},
    },
    "大和撫子WildDances.adapatorvsDRIVE": {
        "song": "大和撫子 -Wild Dances-",
        "composer": "adaptor vs DRIVE.",
        "illustrator": "りゅうら",
        "charters": {"EZ": "Eaimo fixed by NerSAN", "HD": "Eaimo fixed by NerSAN", "IN": "Eaimo vs. CtyNer dancing wildly"},
    },
    "宇宙残骸少女CosmicDustyGirl.辻原一郎": {
        "song": "宇宙残骸少女 (Cosmic Dusty Girl)",
        "composer": "辻原一郎",
        "illustrator": "TOTOTO",
        "charters": {"EZ": "不喜欢键的COC", "HD": "不喜欢线的COC", "IN": "～漂泊者～凹酱"},
    },
    "尊師TheGuru.rider": {
        "song": "尊師 ～The Guru～",
        "composer": "rider",
        "illustrator": "1B",
        "charters": {"EZ": "M3d1uM", "HD": "M3d1uM", "IN": "奥術 ~The Empery~"},
    },
    "幻影鬼魅PLEASE.R300K": {
        "song": "幻影鬼魅 (PLEASE)",
        "composer": "R300K",
        "illustrator": "RM Design Team (青鸟 modified)",
        "charters": {"EZ": "COC", "HD": "COC", "IN": "M3d1uM", "AT": "imd visual charter \"Rikko\" since 2014"},
    },
    "幽世桔梗.Capchiifeatまるもこ": {
        "song": "幽世桔梗",
        "composer": "Capchii feat. まるもこ",
        "illustrator": "瀬名",
        "charters": {"EZ": "RipHall vs. Likey", "HD": "RipHall vs. Likey", "IN": "Su1fuR、快斬！"},
    },
    "开心病.闫东炜": {
        "song": "开心病",
        "composer": "闫东炜",
        "illustrator": "昔璃",
        "charters": {"EZ": "HaraKuma", "HD": "HaraKuma", "IN": "Barbarianerman feat. 晨"},
    },
    "彩.MisoilePunch": {
        "song": "彩",
        "composer": "MisoilePunch♪",
        "illustrator": "©2026 Rayark Inc. CYTUS II®",
        "charters": {"EZ": "爬爬", "HD": "凛", "IN": "OPCII_0584_X"},
    },
    "彼方へ名もなき海辺より.打打だいず&月乃": {
        "song": "彼方へ、名もなき海辺より",
        "composer": "打打だいず&月乃",
        "illustrator": "月乃",
        "charters": {"EZ": "打打だいずファンクラブ会長 -- Likey！！！", "HD": "打打だいずファンクラブ会長 -- Likey！！！", "IN": "打打だいずファンクラブ会長 -- Likey！！！"},
    },
    "心の記憶.A39沙包P": {
        "song": "心の記憶",
        "composer": "A-39/沙包P",
        "illustrator": "爱39的Konya",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "N-23"},
    },
    "心之所向.姜米條": {
        "song": "心之所向",
        "composer": "姜米條",
        "illustrator": "笔记RE",
        "charters": {"EZ": "波之所杂", "HD": "波之所杂", "IN": "倪之所爽"},
    },
    "明鏡烈火.MUEvsRekuMochizuki": {
        "song": "明鏡烈火",
        "composer": "M-UE vs. Reku Mochizuki",
        "illustrator": "中本ひょうり",
        "charters": {"EZ": "COC  feat. Su1fuR", "HD": "COC  feat. Su1fuR", "IN": "Arenn Salty feat. LDA"},
    },
    "暗夜苏醒REANIMATE.Warak": {
        "song": "暗夜苏醒 (REANIMATE)",
        "composer": "Warak",
        "illustrator": "MHK (青鸟 modified)",
        "charters": {"EZ": "Deep Dark Ctymax", "HD": "reanimate_6k_nm.imd", "IN": "StupiGGy -The Startline-"},
    },
    "最高傑作.PYKAMIA": {
        "song": "最高傑作",
        "composer": "PYKAMIA",
        "illustrator": "Nai Guozi",
        "charters": {"EZ": "StR-1", "HD": "StR-1", "IN": "_鉄咩兔"},
    },
    "月下缭乱.月見静華vsLUNARiUM": {
        "song": "月下缭乱",
        "composer": "月見静華 vs. LUNARiUM",
        "illustrator": "TNiK",
        "charters": {"EZ": "XMT小咩兔", "HD": "XMT小咩兔", "IN": "iv"},
    },
    "月詠に鳴る.Feryquitousfeat藍月なくる": {
        "song": "月詠に鳴る",
        "composer": "Feryquitous feat.藍月なくる",
        "illustrator": "SEGA (V17AMax modified)",
        "charters": {"EZ": "IUIsauce", "HD": "Salt", "IN": "Myna feat.Sleepyhead", "AT": "StupiGGy"},
    },
    "望影の方舟Six.SeURa": {
        "song": "望影の方舟Six",
        "composer": "Se-U-Ra",
        "illustrator": "鲸弑",
        "charters": {"EZ": "六回目Traveler Scend", "HD": "六回目Traveler Scend", "IN": "六回目Traveler Scend as \"Knight of Arq\""},
    },
    "桜樹街道.kozatosnow": {
        "song": "桜樹街道",
        "composer": "kozato snow",
        "illustrator": "あおお/A-ZERO, morph",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "百九十八"},
    },
    "混乱Confusion.OnlyMyBlackScore": {
        "song": "混乱-Confusion",
        "composer": "Only My Black Score",
        "illustrator": "L-sp4",
        "charters": {"EZ": "StR-1", "HD": "StR-1", "IN": "XMT小咩兔"},
    },
    "游园地.椒盐菠萝": {
        "song": "游园地",
        "composer": "椒盐菠萝",
        "illustrator": "CEM",
        "charters": {"EZ": "野从菠萝", "HD": "野从菠萝", "IN": "椒盐倪尔"},
    },
    "狂喜蘭舞.LeaF": {
        "song": "狂喜蘭舞",
        "composer": "LeaF",
        "illustrator": "DoublePian",
        "charters": {"EZ": "Catcats a.k.a. 無極 vs. H.C.C. fixed by 晨", "HD": "Catcats a.k.a. 無極 vs. H.C.C. fixed by Pcat", "IN": "晨", "AT": "Catcats a.k.a. 無極 vs. H.C.C. fixed by 野从&晨"},
    },
    "瓷岁.茶鸣拾贰律": {
        "song": "瓷岁",
        "composer": "茶鸣拾贰律",
        "illustrator": "茶鸣拾贰律",
        "charters": {"EZ": "『流』年大顺", "HD": "『流』年大顺", "IN": "『兔』年大吉"},
    },
    "白と黒のバケモノ.テヅカ": {
        "song": "白と黒のバケモノ",
        "composer": "テヅカ",
        "illustrator": "久世",
        "charters": {"EZ": "白", "HD": "monochrome ILLUSION", "IN": "Simon_Axis"},
    },
    "百鬼夜行.SaladSavior": {
        "song": "百鬼֎夜行",
        "composer": "Salad Savior",
        "illustrator": "軽目くお (Ctymax modified)",
        "charters": {"EZ": "Magazet", "HD": "Magazet", "IN": "～Algax vs. RipHall～"},
    },
    "盏茗.茶鸣拾贰律": {
        "song": "盏茗",
        "composer": "茶鸣拾贰律",
        "illustrator": "茶鸣拾贰律",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "NerSAN sipping XMTea"},
    },
    "祈-我ら神祖と共に歩む者なり-.光吉猛修VS穴山大輔VSKaiVS水野健治VS大国奏音": {
        "song": "祈 -我ら神祖と共に歩む者なり-",
        "composer": "光吉猛修 VS 穴山大輔 VS Kai VS 水野健治 VS 大国奏音",
        "illustrator": "SEGA (V17AMax modified)",
        "charters": {"EZ": "Su1fuRikko \"SouRce of the metaveRse\"", "HD": "Su1fuRikko × rN \"judgemeNt fRom the cataStRophy\"", "IN": "兔咩小 VS 咩小兔 VS 小兔咩 VS 咩兔小 VS 兔小咩", "AT": "フィグロス譜面チーム \"Rikko feat. Ner\" -Pray for \"PHI\"-"},
    },
    "神話.PicaM2U": {
        "song": "神話",
        "composer": "Pica & M2U",
        "illustrator": "mology (青鸟&V17AMax Modified)",
        "charters": {"EZ": "雑", "HD": "波", "IN": "P & U"},
    },
    "聖夜讃歌.A39沙包P": {
        "song": "聖夜讃歌",
        "composer": "A-39/沙包P",
        "illustrator": "绀屋",
        "charters": {"EZ": "爽夜讃歌", "HD": "爽夜讃歌", "IN": "NerSANTA & Gausbell"},
    },
    "華灯爱.闫东炜": {
        "song": "華灯爱",
        "composer": "闫东炜",
        "illustrator": "IvyTowers",
        "charters": {"EZ": "HaraKuma", "HD": "HaraKuma", "IN": "Barbarianerman"},
    },
    "萤火虫の怨.闫东炜": {
        "song": "萤火虫の怨",
        "composer": "闫东炜",
        "illustrator": "L-sp4",
        "charters": {"EZ": "阿爽 & 百九十八", "HD": "阿爽 & 百九十八", "IN": "阿爽 & 百九十八"},
    },
    "蝎虎天体Lacertid.CreamvsDaily天利": {
        "song": "蝎虎天体 -Lacertid-",
        "composer": "Cream vs. Daily天利",
        "illustrator": "白 & 小鹏xpeng",
        "charters": {"EZ": "StR-1", "HD": "StR-1", "IN": "Ctymax vs. IUIsauce -村头烤鱼蘸凹酱-"},
    },
    "贝多芬祝福BeethovenBlessing.Nauts": {
        "song": "贝多芬祝福 (Beethoven Blessing)",
        "composer": "Nauts",
        "illustrator": "RM Design Team (青鸟 modified)",
        "charters": {"EZ": "StupiGGy", "HD": "Blessing beyond myself.", "IN": "Salt feat. XMT小咩兔"},
    },
    "重生.姜米條": {
        "song": "重生",
        "composer": "姜米條",
        "illustrator": "昔璃&TNiK",
        "charters": {"EZ": "Barbarianerman", "HD": "Barbarianerman", "IN": "Barbarianerman"},
    },
    "雪降りメリクリ.A39": {
        "song": "雪降り、メリクリ",
        "composer": "A-39",
        "illustrator": "犀牛坨动画工坊",
        "charters": {"EZ": "Merry xmAS", "HD": "Merry ChristymAxS", "IN": "N\\erry Xmas"},
    },
    "雪降り雪が降っている.AiSSw夜輪ft結月ゆかり": {
        "song": "雪降り ~雪が降っている~",
        "composer": "AiSS w/ 夜輪 ft. 結月ゆかり",
        "illustrator": "Vios.NoFurry.git",
        "charters": {"EZ": "Su1fuR", "HD": "Su1fuR", "IN": "XMT after BarbarNerSAN", "AT": "小咩兔的多指课堂 vs. 上课睡大觉"},
    },
    "零號車輛.seatrus": {
        "song": "零號車輛",
        "composer": "seatrus",
        "illustrator": "2AI4wU4",
        "charters": {"EZ": "零號宇夜", "HD": "壹號阿爽", "IN": "Pcat【零】198"},
    },
    "青丘.BLACK0": {
        "song": "青丘",
        "composer": "BLACK 0",
        "illustrator": "BLACK 0",
        "charters": {"EZ": "Ctymax", "HD": "Su1fuR", "IN": "KillJoy"},
    },
    "青芽.茶鸣拾贰律": {
        "song": "青芽",
        "composer": "茶鸣拾贰律",
        "illustrator": "茶鸣拾贰律",
        "charters": {"EZ": "生根发芽的小咩兔", "HD": "逆流而上的小咩兔", "IN": "Hook vs. _鉄"},
    },
    "风屿.闫东炜": {
        "song": "风屿",
        "composer": "闫东炜",
        "illustrator": "cycats",
        "charters": {"EZ": "Arenn Saki vs. Catcats vs. 百九十八", "HD": "Arenn Saki vs. Catcats vs. 百九十八", "IN": "Arenn Saki vs. Catcats vs. 百九十八", "AT": "JKy"},
    },
    "黄金之城GOLDTOWN.Memme": {
        "song": "黄金之城 (GOLD TOWN)",
        "composer": "MEMME",
        "illustrator": "RM Design Team (青鸟 modified)",
        "charters": {"EZ": "Passport:Visitor", "HD": "Passport:Constructor", "IN": "Passport:Governor"},
    },
}

#: 曲名 → 完整 id（用于「只给曲名」的查询）
_BY_SONG: dict[str, str] = {entry["song"]: key for key, entry in INFO.items()}
#: 小写曲名 → 完整 id（大小写不敏感）
_BY_SONG_LOWER: dict[str, str] = {name.lower(): key for name, key in _BY_SONG.items()}


def song_id_exists(song_id: str) -> bool:
    return song_id in DIFFICULTY


def resolve_id(raw: str) -> str:
    """把用户输入解析成完整 id。

    接受三种形态：

    - 完整 id（``Glaciaxion.SunsetRay``）→ 原样返回
    - 曲名（``Glaciaxion``）→ 查表
    - 曲名大小写不同（``glaciaxion``）→ 查表

    解析不出来时返回空串（**不猜**）。
    """
    text = (raw or "").strip()
    if not text:
        return ""
    if text in DIFFICULTY:
        return text
    if text in _BY_SONG:
        return _BY_SONG[text]
    lowered = text.lower()
    if lowered in _BY_SONG_LOWER:
        return _BY_SONG_LOWER[lowered]
    return ""


def constants_of(song_id: str) -> dict[str, float]:
    """某首歌的定数（只返回存在的难度）。"""
    table = DIFFICULTY.get(song_id) or {}
    return {key: float(value) for key, value in table.items() if value is not None}


def max_constant(song_id: str) -> float:
    """最高定数（推荐难度排序用）。没有数据时给 0.0。"""
    values = list(constants_of(song_id).values())
    return max(values) if values else 0.0


def song_payload(song_id: str) -> dict[str, Any]:
    """合成一首歌的完整信息（定数 + 元数据）。**永远是纯 JSON 可序列化**。"""
    info = INFO.get(song_id) or {}
    constants = constants_of(song_id)
    charters = info.get("charters") or {}
    return {
        "id": song_id,
        "song": info.get("song") or song_id.split(".")[0],
        "composer": info.get("composer") or (song_id.split(".")[1] if "." in song_id else ""),
        "illustrator": info.get("illustrator") or "",
        "constants": constants,
        "charters": {key: charters.get(key, "") for key in DIFFICULTIES if charters.get(key)},
        "difficulties": [key for key in DIFFICULTIES if key in constants],
        "max_constant": max_constant(song_id),
    }


def _tokenise(text: str) -> list[str]:
    """把查询词切成小写词元（空格 / 标点分隔）。"""
    return [part for part in re.split(r"[\s\-_.:!()]+", (text or "").lower()) if part]


def search_songs(keyword: str, *, limit: int = 5) -> list[dict[str, Any]]:
    """搜歌。给「曲名 / 曲师 / 画师 / id」任一命中就算。

    排序规则（与原插件 `/songs/search` 的意图一致）：

    1. id 完全等于查询 → 最前
    2. 曲名完全等于查询（大小写不敏感）→ 次之
    3. 曲名以查询开头
    4. 曲名包含查询
    5. 曲师或画师包含查询
    6. 其余按最高定数降序

    同一档内按最高定数降序、再按曲名升序，保证结果稳定。
    """
    query = (keyword or "").strip()
    if not query:
        return []
    lowered = query.lower()
    tokens = _tokenise(query)

    scored: list[tuple[int, float, str]] = []
    for song_id, info in INFO.items():
        name = str(info.get("song") or "")
        lowered_name = name.lower()
        composer = str(info.get("composer") or "").lower()
        illustrator = str(info.get("illustrator") or "").lower()
        haystack = f"{lowered_name} {composer} {illustrator} {song_id.lower()}"

        rank = 0
        if song_id.lower() == lowered:
            rank = 100
        elif lowered_name == lowered:
            rank = 90
        elif lowered_name.startswith(lowered):
            rank = 80
        elif lowered in lowered_name:
            rank = 70
        elif tokens and all(token in haystack for token in tokens):
            rank = 60 if lowered in haystack else 50
        elif lowered in haystack:
            rank = 40
        if rank == 0:
            continue
        scored.append((rank, max_constant(song_id), name))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    picked = scored[: max(1, limit)]
    by_name = {entry["song"]: key for key, entry in INFO.items()}
    return [song_payload(by_name[name]) for _rank, _const, name in picked]


def all_songs() -> list[dict[str, Any]]:
    """全部曲目（按最高定数降序）。``phi_song_list`` 用。"""
    rows = [song_payload(song_id) for song_id in INFO]
    rows.sort(key=lambda row: (-row["max_constant"], row["song"]))
    return rows


def hardest_songs(limit: int = 10) -> list[dict[str, Any]]:
    """定数最高的几首。"""
    return all_songs()[: max(1, limit)]


__all__ = [
    "DIFFICULTIES",
    "DIFFICULTY",
    "DIFFICULTY_NAMES",
    "INFO",
    "all_songs",
    "constants_of",
    "hardest_songs",
    "max_constant",
    "resolve_id",
    "search_songs",
    "song_id_exists",
    "song_payload",
]
