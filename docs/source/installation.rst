Installation
============

Get your credentials
--------------------

1. If you don't have a WEkEO account, please self register through the WEkEO `registration form <https://data.wekeo.copernicus.eu/register/>`_, then proceed to the step below. Alternatively, you can use your EUMETSAT or CMEMS credentials.
2. Store your credentials in the file `$HOME/.hdarc`. The simplest way is to let the client do it: run the code
   below in a terminal or a notebook, enter your username and password, and they will be checked and saved for you.

    .. code-block:: python

        import hda

        hda.login()

   The same happens automatically the first time you create a :class:`hda.api.Client` without any credentials,
   if you are working in a terminal or a notebook.

   Alternatively, create the file yourself from the following template:

    .. code-block:: ini

        user: username
        password: password

Install the WEkEO HDA client
----------------------------
The WEkEO HDA client is a Python 3 based library.

The package is available both on Pypi and Conda-Forge, so, depending on your requirements you can either install it via pip or via conda:

     .. code-block:: shell

        pip install hda

or

    .. code-block:: shell

        conda install conda-forge::hda

This will also install the required dependencies.

If you want to be able to download products from WEkEO directly to an S3 bucket, install the optional dependecies as well:

     .. code-block:: shell

        pip install hda[s3]
