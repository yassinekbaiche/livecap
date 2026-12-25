# Chaquopy : les callbacks utilises depuis Python doivent etre conserves.
-keep class fr.livecap.app.ProgressReporter { *; }
-keep class fr.livecap.app.DownloadControl { *; }

# Room / WorkManager : les bases generees sont instanciees par reflexion
# (constructeur sans argument). Avec R8 d'AGP 9, le constructeur de
# WorkDatabase_Impl etait supprime malgre la regle consumer de Room.
-keep class * extends androidx.room.RoomDatabase { <init>(); }
