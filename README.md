Keeps Raindrop.io and GoodLinks in step: the same bookmarks, with the same tags, and with Raindrop's `_readlater` tag matching GoodLinks' unread status. Deleting a bookmark in one app moves it to the Trash in the other. New favorites in News Explorer are added to both as unread, using a shortcut named "News Explorer Favorites".

To include News Explorer favorites, open [News Explorer Favorites.shortcut](News%20Explorer%20Favorites.shortcut) on your Mac, click Add Shortcut, and keep its name. It only reads the address and title of each favorite. The first sync after that also adds your existing favorites. Tested with News Explorer 2.2.14 on a Mac set to English. Without the shortcut, favorites are skipped.

Run `python3 raindrop_goodlinks_sync.py --help` for commands and the full rules, and `python3 test_sync.py` for the tests, which use fake servers.

Released under the [MIT License](LICENSE).
